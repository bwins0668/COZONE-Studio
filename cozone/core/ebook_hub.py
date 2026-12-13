"""Unified Multi-Source Ebook Hub bridging Legado full-book sources and public-domain providers.

Combines:
1. Built-in zero-login full-book Legado 3.0 sources from ``cozone/resources/builtin_ebook_sources.json``
   (gracefully returning ``[]`` when absent/empty during Stage 1 and hot-reloading on mtime changes)
   plus user-imported declarative Legado sources in ``settings.app_dir() / "custom_ebook_sources.json"``.
2. COZONE's existing anonymous public-domain & open-access providers (``WikisourceProvider`` zh/en,
   ``StandardEbooksProvider``, ``GutenbergProvider``, ``ArchiveBooksProvider``, ``DoabBooksProvider``,
   ``ArxivBooksProvider``) plus custom OPDS feeds via ``OpdsProvider``.
"""
from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait as futures_wait
from dataclasses import replace
import hashlib
import inspect
import ipaddress
import json
import logging
import os
from pathlib import Path
import re
import sys
import threading
import time
import unicodedata
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin, urlsplit

from . import durable, settings
from .aggregation_models import CatalogItem
from .book_providers import (
    ArchiveBooksProvider,
    GutenbergProvider,
    StandardEbooksProvider,
)
from .ebook_ast import (
    BookMetadata,
    CATEGORY_LABELS,
    STANDARD_CATEGORIES,
    normalize_category_key,
)
from .open_books_ext import ArxivBooksProvider, DoabBooksProvider
from .opds_provider import OpdsProvider
from .wikisource_provider import WikisourceProvider

if TYPE_CHECKING:
    from .ebook_store import EbookStore
    from .ebook_stream_reader import EbookStreamSession

_log = logging.getLogger("cozone.ebook_hub")

MAX_CUSTOM_IMPORT_BYTES = 4 * 1024 * 1024
MAX_CUSTOM_SOURCES = 500
HEALTH_TTL_SECONDS = 86400
DEFAULT_SEARCH_MAX_WORKERS = 24
FAST_SEARCH_BUDGET_S = 2.35
FAST_BROWSE_BUDGET_S = 2.35
FAST_CONNECT_TIMEOUT_S = 1.3
FAST_READ_TIMEOUT_S = 2.2
PARTIAL_EMIT_INTERVAL_S = 0.18
PARTIAL_MIN_FIRST_HITS = 4
DISCOVER_CACHE_FILENAME = "ebook_discover_cache.json"
DISCOVER_CACHE_TTL_SECONDS = 1800
DISCOVER_CACHE_REVALIDATE_AFTER_S = 60.0
DISCOVER_CACHE_MAX_ENTRIES = 32
DISCOVER_CACHE_MAX_ITEMS = 48
LEGADO_DEFAULT_FORMATS: list[str] = ["在线全本", "TXT", "PDF", "EPUB"]

_SAFE_CACHE_CARD_KEYS: tuple[str, ...] = (
    "title",
    "author",
    "authors",
    "category",
    "category_key",
    "intro",
    "cover_url",
    "book_url",
    "source_id",
    "source_name",
    "formats",
    "kind",
    "latest_chapter",
    "weight",
    "source_count",
    "item_id",
    "year",
    "language",
    "isbn",
    "license",
)

_DROP_WORDS: tuple[str, ...] = (
    "判决书",
    "裁定书",
    "决定书",
    "调解书",
    "纠纷",
    "人民法院",
    "人民检察院",
    "公安局",
    "行政复议",
    "著作权",
    "商标",
    "专利",
    "有限公司",
    "股份有限公司",
)

_UNSAFE_SCRIPT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"@js\s*:", re.IGNORECASE),
    re.compile(r"<\s*/?\s*js\s*>", re.IGNORECASE),
    re.compile(r"\bjavascript\s*:", re.IGNORECASE),
    re.compile(r"\bvbscript\s*:", re.IGNORECASE),
    re.compile(r"\b(?:java|Packages)\s*\.[A-Za-z_]", re.ASCII),
    re.compile(r"\b(?:eval|Function)\s*\(", re.ASCII),
)

_AUTH_HEADER_KEYS: frozenset[str] = frozenset({
    "cookie",
    "authorization",
    "proxy-authorization",
    "x-api-key",
    "x-auth-token",
})

_SOURCE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_BOOK_BRACKETS_RE = re.compile(r"[《》〈〉「」『』【】\[\]()（）\s]+")
_AUTHOR_PREFIX_RE = re.compile(r"^(?:作者|著|编著|译者|撰)\s*[:：]\s*")
_AUTHOR_SUFFIX_RE = re.compile(r"\s*(?:著|编著|撰|编)\s*$")
_AUTHOR_SEP_RE = re.compile(r"\s*[,;，；、/&]+\s*")
_EXPLORE_SPLIT_RE = re.compile(r"(?:\r?\n|&&)+")

# Built-in public-domain & open-access provider specs:
# (source_id, display_name, group_label, supported_categories, default_formats, probe_query, weight)
_PUBLIC_PROVIDER_SPECS: tuple[tuple[str, str, str, tuple[str, ...], tuple[str, ...], str, int], ...] = (
    ("wikisource_zh", "维基文库 · 中文", "公版古籍", ("classic", "literature"), ("EPUB",), "史记", 88),
    ("wikisource_en", "Wikisource · English", "公版名著", ("classic", "literature"), ("EPUB",), "Odyssey", 76),
    ("standard_ebooks", "Standard Ebooks", "公版名著", ("literature", "classic"), ("EPUB", "AZW3"), "Sherlock", 85),
    ("gutenberg", "Project Gutenberg", "公版名著", ("literature", "classic"), ("EPUB", "TXT"), "Austen", 82),
    (
        "archive_books",
        "Internet Archive · 电子书",
        "开放馆藏",
        ("literature", "classic", "academic"),
        ("EPUB", "PDF", "TXT"),
        "history",
        72,
    ),
    ("doab_books", "DOAB 开放学术图书", "学术开放获取", ("academic",), ("PDF", "EPUB"), "computer science", 84),
    ("arxiv_books", "arXiv 开放预印本", "学术开放获取", ("academic",), ("PDF",), "machine learning", 83),
)

_CURATED_PUBLIC_QUERIES: dict[str, tuple[tuple[str, str], ...]] = {
    "classic": (
        ("wikisource_zh", "论语"),
        ("wikisource_zh", "红楼梦"),
        ("wikisource_en", "Homer"),
        ("gutenberg", "Plato"),
    ),
    "literature": (
        ("wikisource_zh", "鲁迅"),
        ("standard_ebooks", "fiction"),
        ("gutenberg", "Dickens"),
    ),
    "academic": (
        ("doab_books", "computer science"),
        ("arxiv_books", "artificial intelligence"),
    ),
    "all": (
        ("wikisource_zh", "史记"),
        ("standard_ebooks", "Sherlock"),
        ("doab_books", "computer science"),
        ("arxiv_books", "deep learning"),
    ),
}

_PROVIDER_ALIAS: dict[str, str] = {
    "wikisource": "wikisource_zh",
}


def _make_cancel_fn(cancel):
    if cancel is None:
        return None
    if callable(cancel):
        return lambda: bool(cancel())
    is_set = getattr(cancel, "is_set", None)
    if callable(is_set):
        return lambda: bool(is_set())
    return None


def _is_cancelled(cancel_fn) -> bool:
    return bool(cancel_fn is not None and cancel_fn())


def _default_builtin_sources_path() -> Path:
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bundled = Path(meipass) / "cozone" / "resources" / "builtin_ebook_sources.json"
        if bundled.is_file():
            return bundled
    return Path(__file__).resolve().parents[1] / "resources" / "builtin_ebook_sources.json"


def _file_sig(path: Path) -> tuple[int, int] | None:
    try:
        if not path.is_file() or path.is_symlink():
            return None
        st = path.stat()
        return (int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return None


def _norm_title_key(title: str) -> str:
    txt = unicodedata.normalize("NFC", (title or "").strip()).casefold()
    return _BOOK_BRACKETS_RE.sub("", txt)


def _norm_author_key(author: str) -> str:
    txt = unicodedata.normalize("NFC", (author or "").strip())
    txt = _AUTHOR_PREFIX_RE.sub("", txt)
    txt = _AUTHOR_SUFFIX_RE.sub("", txt)
    if not txt:
        return ""
    primary = _AUTHOR_SEP_RE.split(txt)[0].strip().casefold()
    if primary in ("佚名", "未知", "群星", "unknown", "anonymous", "不详"):
        return ""
    return _BOOK_BRACKETS_RE.sub("", primary)


def _dedup_book_key(title: str, author: str) -> tuple[str, str]:
    return (_norm_title_key(title), _norm_author_key(author))


def _is_noise_title(title: str) -> bool:
    t = (title or "").strip()
    if not t:
        return True
    return any(word in t for word in _DROP_WORDS)


def _validate_public_url_syntax(raw_url: str) -> str:
    """Validate declarative HTTP(S) base/rule URL without credentials or private/local hosts."""
    if not isinstance(raw_url, str):
        return ""
    cleaned = raw_url.strip()
    if "#" in cleaned:
        cleaned = cleaned.split("#", 1)[0].strip()
    if not cleaned or len(cleaned) > 2048 or any(ord(c) < 33 or ord(c) == 127 for c in cleaned):
        return ""
    try:
        parts = urlsplit(cleaned)
        port = parts.port
    except ValueError:
        return ""
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").rstrip(".").lower()
    if (
        scheme not in ("http", "https")
        or not host
        or parts.username is not None
        or parts.password is not None
        or (port is not None and not 1 <= port <= 65535)
        or "%" in host
    ):
        return ""
    if host in ("localhost", "localhost.localdomain") or host.endswith(
        (".local", ".internal", ".arpa", ".localhost")
    ):
        return ""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if "." not in host:
            return ""
    else:
        mapped = getattr(ip, "ipv4_mapped", None)
        if not (mapped or ip).is_global:
            return ""
    return cleaned


def _find_unsafe_script_reason(value: object, path: str = "root") -> str:
    """Recursively ensure zero @js:, <js>, eval(), javascript:, or Java bridge calls exist."""
    if isinstance(value, str):
        for pat in _UNSAFE_SCRIPT_PATTERNS:
            if pat.search(value):
                return f"字段 {path} 含有不安全的脚本指令 ({pat.pattern})"
        return ""
    if isinstance(value, dict):
        for k, v in value.items():
            reason = _find_unsafe_script_reason(v, f"{path}.{k}")
            if reason:
                return reason
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            reason = _find_unsafe_script_reason(item, f"{path}[{idx}]")
            if reason:
                return reason
    return ""


def _fallback_parse_explore_categories(source_cfg: dict) -> list[dict]:
    """Pure-Python fallback category parser matching ``ebook_legado_engine.parse_explore_categories``."""
    base_url = str(source_cfg.get("bookSourceUrl") or "").strip()
    out: list[dict] = []
    seen_urls: set[str] = set()

    raw_cats = source_cfg.get("categories")
    if isinstance(raw_cats, list):
        for entry in raw_cats:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or entry.get("title") or "").strip()
            raw_u = str(entry.get("url") or "").strip()
            if not name or not raw_u:
                continue
            full_u = urljoin(base_url + "/", raw_u) if base_url else raw_u
            if full_u in seen_urls:
                continue
            seen_urls.add(full_u)
            std = str(entry.get("standard_cat") or "").strip().lower()
            if std not in CATEGORY_LABELS or std == "all":
                std = normalize_category_key(name)
            out.append({"name": name, "standard_cat": std, "url": full_u})
        if out:
            return out

    raw_explore = source_cfg.get("exploreUrl")
    if isinstance(raw_explore, str) and raw_explore.strip():
        txt = raw_explore.strip()
        if txt.startswith("["):
            try:
                parsed = json.loads(txt)
            except ValueError:
                parsed = None
            if isinstance(parsed, list):
                for entry in parsed:
                    if not isinstance(entry, dict):
                        continue
                    name = str(entry.get("title") or entry.get("name") or "").strip()
                    raw_u = str(entry.get("url") or "").strip()
                    if not name or not raw_u:
                        continue
                    full_u = urljoin(base_url + "/", raw_u) if base_url else raw_u
                    if full_u in seen_urls:
                        continue
                    seen_urls.add(full_u)
                    out.append({
                        "name": name,
                        "standard_cat": normalize_category_key(name),
                        "url": full_u,
                    })
                return out

        for token in _EXPLORE_SPLIT_RE.split(txt):
            part = token.strip()
            if "::" not in part:
                continue
            name, raw_u = part.split("::", 1)
            name, raw_u = name.strip(), raw_u.strip()
            if not name or not raw_u:
                continue
            full_u = urljoin(base_url + "/", raw_u) if base_url else raw_u
            if full_u in seen_urls:
                continue
            seen_urls.add(full_u)
            out.append({
                "name": name,
                "standard_cat": normalize_category_key(name),
                "url": full_u,
            })
    return out


def _parse_categories_for_source(source_cfg: dict) -> list[dict]:
    try:
        from .ebook_legado_engine import parse_explore_categories

        parsed = parse_explore_categories(source_cfg)
        if isinstance(parsed, list):
            return parsed
    except Exception:
        pass
    return _fallback_parse_explore_categories(source_cfg)


def _normalize_legado_entry(
    raw: dict,
    *,
    builtin: bool,
    strict: bool = False,
) -> tuple[dict | None, str]:
    """Validate and normalize a declarative Legado book-source dictionary."""
    if not isinstance(raw, dict):
        return None, "书源条目不是 JSON 对象"

    name = str(raw.get("bookSourceName") or raw.get("name") or "").strip()
    raw_url = str(raw.get("bookSourceUrl") or raw.get("url") or "").strip()
    if not name:
        return None, "缺少书源名称 (bookSourceName)"
    base_url = _validate_public_url_syntax(raw_url)
    if not base_url:
        return None, "书源地址无效、含账号凭据或非公开 HTTP(S) 地址"

    # Reject login-gated sources
    for login_field in ("loginUrl", "loginUi", "loginCheckJs"):
        val = raw.get(login_field)
        if isinstance(val, str) and val.strip():
            return None, f"不支持需登录或含验证码门禁的书源 ({login_field})"
        if isinstance(val, (list, dict)) and val:
            return None, f"不支持需登录界面的书源 ({login_field})"

    # Reject audio / file-only non-text bookSourceType
    src_type = raw.get("bookSourceType", 0)
    if src_type not in (0, "0", None, ""):
        return None, f"不支持非文本类书源类型 (bookSourceType={src_type})"

    # Validate headers (allow dict or JSON string; reject hardcoded auth cookies/tokens)
    raw_header = raw.get("header")
    headers: dict[str, str] = {}
    if isinstance(raw_header, str) and raw_header.strip():
        try:
            parsed_hdr = json.loads(raw_header)
            if isinstance(parsed_hdr, dict):
                raw_header = parsed_hdr
            elif strict:
                return None, "header 字段不是合法的 JSON 对象"
        except ValueError:
            if strict:
                return None, "header 字段无法解析为 JSON 对象"
            raw_header = {}
    if isinstance(raw_header, dict):
        for hk, hv in raw_header.items():
            if not isinstance(hk, str) or not isinstance(hv, str):
                continue
            if hk.strip().lower() in _AUTH_HEADER_KEYS and hv.strip():
                return None, f"不支持携带登录凭据请求头的书源 ({hk})"
            if "\r" in hk or "\n" in hk or "\r" in hv or "\n" in hv:
                return None, "header 含非法换行符"
            headers[hk.strip()] = hv.strip()

    # Reject unsafe @js: / <js> / eval() scripts anywhere in rule fields
    script_reason = _find_unsafe_script_reason(raw)
    if script_reason:
        return None, script_reason

    # Verify essential book reading rules (TOC + Content + Search or Explore)
    rule_toc = raw.get("ruleToc")
    rule_content = raw.get("ruleContent")
    has_toc = isinstance(rule_toc, dict) and bool(
        str(rule_toc.get("chapterList") or "").strip()
        and str(rule_toc.get("chapterUrl") or "").strip()
    )
    has_content = isinstance(rule_content, dict) and bool(
        str(rule_content.get("content") or "").strip()
    )
    if not has_toc or not has_content:
        return None, "缺少章节目录规则 (ruleToc) 或正文提取规则 (ruleContent)"

    search_url = str(raw.get("searchUrl") or "").strip()
    categories = _parse_categories_for_source({**raw, "bookSourceUrl": base_url})
    if not search_url and not categories:
        return None, "书源须至少包含搜索地址 (searchUrl) 或分类发现地址 (exploreUrl)"

    raw_sid = str(raw.get("source_id") or "").strip()
    if raw_sid and _SOURCE_ID_RE.fullmatch(raw_sid):
        source_id = raw_sid
    else:
        prefix = "legado_" if builtin else "custom_"
        digest = hashlib.sha256(base_url.encode("utf-8")).hexdigest()[:12]
        source_id = f"{prefix}{digest}"

    raw_weight = raw.get("weight", raw.get("customOrder", 60 if builtin else 50))
    try:
        weight = max(-1000, min(10000, int(raw_weight)))
    except (TypeError, ValueError):
        weight = 60 if builtin else 50

    raw_latency = raw.get("preset_latency_ms", raw.get("latency_ms"))
    latency_ms: int | None = None
    if isinstance(raw_latency, (int, float)) and not isinstance(raw_latency, bool) and raw_latency >= 0:
        latency_ms = int(round(raw_latency))

    default_enabled = raw.get("enabled", True)
    if not isinstance(default_enabled, bool):
        default_enabled = True

    group_default = "内置全本书源" if builtin else "自定义书源"
    group = str(raw.get("bookSourceGroup") or group_default).strip() or group_default

    normalized = {
        "source_id": source_id,
        "bookSourceName": name[:128],
        "bookSourceGroup": group[:64],
        "bookSourceUrl": base_url,
        "enabled": default_enabled,
        "builtin": builtin,
        "weight": weight,
        "latency_ms": latency_ms,
        "preset_latency_ms": latency_ms,
        "header": headers,
        "charset": str(raw.get("charset") or "utf-8").strip() or "utf-8",
        "categories": categories,
        "exploreUrl": str(raw.get("exploreUrl") or "").strip(),
        "searchUrl": search_url,
        "searchMethod": str(raw.get("searchMethod") or "GET").strip().upper() or "GET",
        "searchBody": str(raw.get("searchBody") or "").strip(),
        "ruleExplore": dict(raw["ruleExplore"]) if isinstance(raw.get("ruleExplore"), dict) else {},
        "ruleSearch": dict(raw["ruleSearch"]) if isinstance(raw.get("ruleSearch"), dict) else {},
        "ruleBookInfo": dict(raw["ruleBookInfo"]) if isinstance(raw.get("ruleBookInfo"), dict) else {},
        "ruleToc": dict(rule_toc),
        "ruleContent": dict(rule_content),
    }
    if isinstance(raw.get("verified_sample"), dict):
        normalized["verified_sample"] = dict(raw["verified_sample"])
    return normalized, ""


def _extract_raw_source_list(payload: object) -> list:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        if isinstance(payload.get("sources"), list):
            return payload["sources"]
        if isinstance(payload.get("items"), list):
            return payload["items"]
        if "bookSourceUrl" in payload or "bookSourceName" in payload:
            return [payload]
    return []


def _sanitize_cache_card(card: dict, *, include_alts: bool = True) -> dict | None:
    """Return a clean, token-free, JSON-safe subset of a book card for SWR disk cache."""
    if not isinstance(card, dict):
        return None
    title = str(card.get("title") or "").strip()[:200]
    if not title or _is_noise_title(title):
        return None
    clean: dict[str, object] = {}
    for key in _SAFE_CACHE_CARD_KEYS:
        if key not in card:
            continue
        val = card[key]
        if key in ("book_url", "cover_url"):
            if isinstance(val, str) and val.strip():
                safe_u = _validate_public_url_syntax(val.strip())
                clean[key] = safe_u
            else:
                clean[key] = ""
        elif key == "intro":
            clean[key] = str(val or "").strip()[:400]
        elif key in ("formats", "authors"):
            if isinstance(val, (list, tuple)):
                clean[key] = [str(v).strip()[:48] for v in val[:12] if str(v).strip()]
        elif key in ("weight", "source_count"):
            try:
                clean[key] = int(val)
            except (TypeError, ValueError):
                pass
        elif isinstance(val, (str, int, float, bool)) or val is None:
            clean[key] = val[:200] if isinstance(val, str) else val
    clean["title"] = title
    if not clean.get("author"):
        clean["author"] = "佚名"
    if include_alts:
        raw_alts = card.get("alternative_hits")
        alts: list[dict] = []
        if isinstance(raw_alts, list):
            for alt in raw_alts[:5]:
                san = _sanitize_cache_card(alt, include_alts=False)
                if san is not None:
                    alts.append(san)
        clean["alternative_hits"] = alts
        clean["source_count"] = max(int(clean.get("source_count") or 1), 1 + len(alts))
    return clean


def _make_interactive_legado_fetch_fn(
    *,
    connect_timeout: float = FAST_CONNECT_TIMEOUT_S,
    read_timeout: float = FAST_READ_TIMEOUT_S,
    cancel_fn=None,
    deadline_mono: float | None = None,
):
    """Build an SSRF-checked HTTP fetch_fn with tight (connect, read) timeout and deadline abort."""
    from .ebook_legado_engine import (
        MAX_REDIRECT_HOPS,
        MAX_RESPONSE_BYTES,
        validate_public_http_url,
    )
    import requests

    def _fetch(
        url: str,
        method: str,
        headers: dict[str, str],
        body_bytes: bytes | None,
        timeout: float,
        proxy: str | None,
    ) -> tuple[int, str, bytes, dict[str, str]]:
        current_url = url
        cur_method = (method or "GET").upper()
        cur_body = body_bytes if cur_method in ("POST", "PUT", "PATCH") else None
        cur_headers = dict(headers or {})
        proxies = {"http": proxy, "https": proxy} if proxy else None
        base_read = min(float(read_timeout), max(0.5, float(timeout)))
        base_conn = min(float(connect_timeout), base_read)

        session = requests.Session()
        session.trust_env = False
        try:
            for hop in range(MAX_REDIRECT_HOPS + 1):
                if _is_cancelled(cancel_fn):
                    raise InterruptedError("电子书请求已取消")
                if deadline_mono is not None and time.monotonic() >= deadline_mono:
                    raise TimeoutError("电子书检索超出时间预算")
                current_url = validate_public_http_url(current_url)
                if _is_cancelled(cancel_fn):
                    raise InterruptedError("电子书请求已取消")
                if deadline_mono is not None:
                    rem = deadline_mono - time.monotonic()
                    if rem <= 0.05:
                        raise TimeoutError("电子书检索超出时间预算")
                    eff_conn = min(base_conn, max(0.2, rem))
                    eff_read = min(base_read, max(0.25, rem))
                else:
                    eff_conn = base_conn
                    eff_read = base_read
                resp = session.request(
                    cur_method,
                    current_url,
                    headers=cur_headers,
                    data=cur_body,
                    timeout=(eff_conn, eff_read),
                    allow_redirects=False,
                    stream=True,
                    proxies=proxies,
                )
                try:
                    status = int(resp.status_code)
                    if status in (301, 302, 303, 307, 308):
                        location = (resp.headers.get("Location") or "").strip()
                        if not location:
                            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                            return status, current_url, b"", resp_headers
                        if hop >= MAX_REDIRECT_HOPS:
                            raise ValueError(f"重定向次数超过上限 ({MAX_REDIRECT_HOPS})")
                        next_url = urljoin(current_url, location)
                        next_url = validate_public_http_url(next_url)
                        if status in (301, 302, 303) and cur_method != "HEAD":
                            cur_method = "GET"
                            cur_body = None
                            cur_headers = {
                                k: v
                                for k, v in cur_headers.items()
                                if k.lower() not in ("content-type", "content-length")
                            }
                        if urlsplit(next_url).netloc.lower() != urlsplit(current_url).netloc.lower():
                            cur_headers = {
                                k: v
                                for k, v in cur_headers.items()
                                if k.lower() not in ("host", "origin", "cookie", "authorization")
                            }
                        current_url = next_url
                        continue

                    chunks: list[bytes] = []
                    total = 0
                    for chunk in resp.iter_content(chunk_size=32768):
                        if _is_cancelled(cancel_fn):
                            raise InterruptedError("电子书请求已取消")
                        if deadline_mono is not None and time.monotonic() >= deadline_mono:
                            raise TimeoutError("电子书检索超出时间预算")
                        if not chunk:
                            continue
                        total += len(chunk)
                        if total > MAX_RESPONSE_BYTES:
                            raise ValueError(f"响应体超过大小上限 ({MAX_RESPONSE_BYTES} bytes)")
                        chunks.append(chunk)
                    resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                    return status, current_url, b"".join(chunks), resp_headers
                finally:
                    resp.close()
        finally:
            session.close()
        raise ValueError("HTTP 重定向异常终止")

    return _fetch


class EbookHubService:
    """Federated discovery, zero-login category browsing, search, health probe, and stream bridge."""

    def __init__(
        self,
        *,
        builtin_sources_path: Path | str | None = None,
        app_dir_fn=None,
        fetch_fn=None,
        provider_fetch=None,
        proxy: str | None = None,
        include_public_providers: bool = True,
    ) -> None:
        self._explicit_builtin_path = Path(builtin_sources_path) if builtin_sources_path is not None else None
        self._app_dir_fn = app_dir_fn if callable(app_dir_fn) else settings.app_dir
        self._fetch_fn = fetch_fn
        self._provider_fetch = provider_fetch
        self._proxy = proxy
        self._include_public = bool(include_public_providers)

        self._lock = threading.RLock()
        self._cached_app_dir: Path | None = None
        self._builtin_sig: tuple[int, int] | None = (-1, -1)
        self._custom_sig: tuple[int, int] | None = (-1, -1)
        self._state_sig: tuple[int, int] | None = (-1, -1)
        self._opds_sig: tuple[int, int] | None = (-1, -1)

        self._builtin_legado: list[dict] = []
        self._custom_legado: list[dict] = []
        self._enabled_overrides: dict[str, bool] = {}
        self._health_state: dict[str, dict] = {}
        self._source_latency_ema: dict[str, float] = {}
        self._source_fail_streak: dict[str, int] = {}
        self._discover_cache_sig: tuple[int, int] | None = (-1, -1)
        self._discover_cache_entries: dict[str, dict] = {}
        self._bg_refresh_inflight: set[str] = set()
        self._public_providers: dict[str, object] = {}
        self._opds_providers: dict[str, tuple[dict, OpdsProvider]] = {}

    def _resolve_app_dir(self) -> Path:
        return Path(self._app_dir_fn())

    def _resolve_builtin_path(self) -> Path:
        if self._explicit_builtin_path is not None:
            return self._explicit_builtin_path
        return _default_builtin_sources_path()

    def _custom_sources_path(self, app_dir: Path) -> Path:
        return app_dir / "custom_ebook_sources.json"

    def _source_state_path(self, app_dir: Path) -> Path:
        return app_dir / "ebook_source_state.json"

    def _discover_cache_path(self, app_dir: Path) -> Path:
        return app_dir / DISCOVER_CACHE_FILENAME

    def _load_json_list_safe(self, path: Path) -> list:
        try:
            if not path.is_file() or path.is_symlink():
                return []
            size = path.stat().st_size
            if size <= 0 or size > MAX_CUSTOM_IMPORT_BYTES * 2:
                return []
            raw_text = path.read_text(encoding="utf-8-sig").strip()
            if not raw_text:
                return []
            data = json.loads(raw_text)
            return _extract_raw_source_list(data)
        except (OSError, UnicodeError, ValueError) as exc:
            _log.warning("读取书源列表失败 (%s): %s", path, exc)
            return []

    def _ensure_loaded(self) -> None:
        """Hot-reload built-in Legado sources, custom sources, OPDS feeds, and state on mtime change."""
        with self._lock:
            app_dir = self._resolve_app_dir()
            if self._cached_app_dir != app_dir:
                self._cached_app_dir = app_dir
                self._custom_sig = (-1, -1)
                self._state_sig = (-1, -1)
                self._opds_sig = (-1, -1)
                self._discover_cache_sig = (-1, -1)
                self._discover_cache_entries = {}

            # 1. Built-in zero-login Legado sources (missing/empty during Stage 1 -> [])
            builtin_path = self._resolve_builtin_path()
            b_sig = _file_sig(builtin_path)
            if b_sig != self._builtin_sig:
                self._builtin_sig = b_sig
                rows: list[dict] = []
                seen_ids: set[str] = set()
                if b_sig is not None and b_sig[1] > 0:
                    for raw_entry in self._load_json_list_safe(builtin_path):
                        norm, _ = _normalize_legado_entry(raw_entry, builtin=True, strict=False)
                        if norm is not None and norm["source_id"] not in seen_ids:
                            seen_ids.add(norm["source_id"])
                            rows.append(norm)
                self._builtin_legado = rows

            # 2. User-imported custom Legado sources
            custom_path = self._custom_sources_path(app_dir)
            c_sig = _file_sig(custom_path)
            if c_sig != self._custom_sig:
                self._custom_sig = c_sig
                c_rows: list[dict] = []
                c_seen: set[str] = set()
                if c_sig is not None and c_sig[1] > 0:
                    for raw_entry in self._load_json_list_safe(custom_path)[:MAX_CUSTOM_SOURCES]:
                        norm, _ = _normalize_legado_entry(raw_entry, builtin=False, strict=False)
                        if norm is not None and norm["source_id"] not in c_seen:
                            c_seen.add(norm["source_id"])
                            c_rows.append(norm)
                self._custom_legado = c_rows

            # 3. Persisted enabled overrides & health probe snapshots
            state_path = self._source_state_path(app_dir)
            s_sig = _file_sig(state_path)
            if s_sig != self._state_sig:
                self._state_sig = s_sig
                enabled_map: dict[str, bool] = {}
                health_map: dict[str, dict] = {}
                if s_sig is not None and s_sig[1] > 0:
                    res = durable.read_json(state_path, expect=dict)
                    if isinstance(res.data, dict):
                        raw_en = res.data.get("enabled")
                        if isinstance(raw_en, dict):
                            for k, v in raw_en.items():
                                if isinstance(k, str) and isinstance(v, bool):
                                    enabled_map[k] = v
                        raw_hl = res.data.get("health")
                        if isinstance(raw_hl, dict):
                            for k, v in raw_hl.items():
                                if isinstance(k, str) and isinstance(v, dict):
                                    health_map[k] = dict(v)
                self._enabled_overrides = enabled_map
                self._health_state = health_map

            # 4. Built-in public-domain providers + custom OPDS feeds from SourceStore
            if self._include_public and not self._public_providers:
                self._init_public_providers_locked()

            if self._include_public:
                agg_path = app_dir / "aggregation_sources.json"
                o_sig = _file_sig(agg_path)
                if o_sig != self._opds_sig:
                    self._opds_sig = o_sig
                    self._reload_opds_providers_locked(app_dir, o_sig)

    def _init_public_providers_locked(self) -> None:
        pfetch = self._provider_fetch
        providers: dict[str, object] = {}
        try:
            providers["wikisource_zh"] = WikisourceProvider(
                fetch=pfetch,
                provider_id="wikisource_zh",
                name="维基文库 · 中文",
                language="zh",
            )
            providers["wikisource_en"] = WikisourceProvider(
                fetch=pfetch,
                provider_id="wikisource_en",
                name="Wikisource · English",
                language="en",
            )
            providers["standard_ebooks"] = StandardEbooksProvider(fetch=pfetch)
            providers["gutenberg"] = GutenbergProvider(fetch=pfetch)
            providers["archive_books"] = ArchiveBooksProvider(fetch=pfetch)
            providers["doab_books"] = DoabBooksProvider(fetch=pfetch)
            providers["arxiv_books"] = ArxivBooksProvider(fetch=pfetch)
        except Exception as exc:
            _log.warning("初始化公版书源提供器异常: %s", exc)
        self._public_providers = providers

    def _reload_opds_providers_locked(self, app_dir: Path, sig: tuple[int, int] | None) -> None:
        opds_map: dict[str, tuple[dict, OpdsProvider]] = {}
        if sig is not None and sig[1] > 0:
            try:
                from .aggregation_sources import SourceStore

                for row in SourceStore(app_dir).load():
                    if (
                        row.get("kind") != "ebooks"
                        or row.get("provider") != "opds"
                        or row.get("deleted")
                    ):
                        continue
                    cfg = row.get("config") if isinstance(row.get("config"), dict) else {}
                    sid = str(row.get("id") or "").strip().lower()
                    if not sid:
                        continue
                    prov = OpdsProvider(
                        fetch=self._provider_fetch,
                        feed_url=str(cfg.get("feed_url") or ""),
                        name=str(row.get("name") or "OPDS"),
                        provider_id=sid,
                        contact=str(cfg.get("contact") or ""),
                        search_template=str(cfg.get("search_template") or ""),
                        public_acquisition=bool(cfg.get("public_acquisition", False)),
                    )
                    opds_map[sid] = (dict(row), prov)
            except Exception as exc:
                _log.debug("读取自定义 OPDS 书源跳过: %s", exc)
        self._opds_providers = opds_map

    def _persist_state_locked(self) -> None:
        app_dir = self._resolve_app_dir()
        state_path = self._source_state_path(app_dir)
        payload = {
            "schema": "cozone.ebook-source-state.v1",
            "enabled": self._enabled_overrides,
            "health": self._health_state,
        }
        durable.atomic_write_text(
            state_path,
            json.dumps(payload, ensure_ascii=False, indent=2),
            retries=durable.BACKGROUND_RETRIES,
            max_wait=durable.BACKGROUND_MAX_WAIT,
        )
        self._state_sig = _file_sig(state_path)

    def _canonical_source_id(self, source_id: str) -> str:
        sid = (source_id or "").strip()
        return _PROVIDER_ALIAS.get(sid, sid)

    def _is_enabled_locked(self, source_id: str, default: bool = True) -> bool:
        if source_id in self._enabled_overrides:
            return bool(self._enabled_overrides[source_id])
        return bool(default)

    def _all_legado_configs_locked(self) -> list[dict]:
        merged: list[dict] = []
        seen: set[str] = set()
        for row in (*self._builtin_legado, *self._custom_legado):
            sid = row["source_id"]
            if sid not in seen:
                seen.add(sid)
                merged.append(row)
        return merged

    def _make_legado_engine(self, source_cfg: dict):
        from .ebook_legado_engine import LegadoSourceEngine

        return LegadoSourceEngine(source_cfg, fetch_fn=self._fetch_fn, proxy=self._proxy)

    def _make_interactive_legado_engine(
        self,
        source_cfg: dict,
        *,
        cancel_fn=None,
        deadline_mono: float | None = None,
    ):
        engine = self._make_legado_engine(source_cfg)
        if (
            self._fetch_fn is None
            and deadline_mono is not None
            and getattr(engine, "_fetch_fn", None) is None
            and type(engine).__name__ == "LegadoSourceEngine"
        ):
            engine._fetch_fn = _make_interactive_legado_fetch_fn(
                connect_timeout=FAST_CONNECT_TIMEOUT_S,
                read_timeout=FAST_READ_TIMEOUT_S,
                cancel_fn=cancel_fn,
                deadline_mono=deadline_mono,
            )
        return engine

    def _resolve_fast_budget_s(self, fast_budget_s: float | None, *, default_live_s: float) -> float | None:
        if fast_budget_s is not None:
            val = float(fast_budget_s)
            return max(0.05, val) if val > 0.0 else None
        if self._fetch_fn is None and self._provider_fetch is None and not os.environ.get("PYTEST_CURRENT_TEST"):
            return float(default_live_s)
        return None

    def _record_source_timing(
        self,
        sid: str,
        elapsed_ms: float,
        *,
        ok: bool,
        timed_out: bool = False,
    ) -> None:
        if not sid:
            return
        clamped = max(1.0, min(20000.0, float(elapsed_ms)))
        sample = clamped if ok else max(clamped, 9000.0 if timed_out else 6500.0)
        with self._lock:
            prev = self._source_latency_ema.get(sid)
            if prev is None:
                ema = sample
            else:
                alpha = 0.45 if not ok else 0.35
                ema = (1.0 - alpha) * prev + alpha * sample
            self._source_latency_ema[sid] = round(ema, 2)
            if ok:
                self._source_fail_streak.pop(sid, None)
            else:
                self._source_fail_streak[sid] = min(10, self._source_fail_streak.get(sid, 0) + 1)

    def _source_exec_sort_key_locked(
        self,
        sid: str,
        *,
        weight: int = 50,
        preset_latency_ms: int | None = None,
        default_ms: float = 1800.0,
    ) -> tuple[int, float, int]:
        fails = self._source_fail_streak.get(sid, 0)
        hl = self._health_state.get(sid)
        hl_status = str(hl.get("status") or "").lower() if isinstance(hl, dict) else ""
        hl_lat = hl.get("latency_ms") if isinstance(hl, dict) else None
        ema = self._source_latency_ema.get(sid)
        if ema is not None:
            score_ms = ema + fails * 1500.0
        elif isinstance(hl_lat, (int, float)) and not isinstance(hl_lat, bool) and hl_lat >= 0:
            score_ms = float(hl_lat)
        elif isinstance(preset_latency_ms, (int, float)) and not isinstance(preset_latency_ms, bool) and preset_latency_ms >= 0:
            score_ms = float(preset_latency_ms)
        else:
            score_ms = float(default_ms)
        tier = 0
        if fails >= 2 or hl_status == "offline":
            tier = 2
        elif fails == 1 or hl_status == "degraded":
            tier = 1
        return (tier, score_ms, -int(weight))

    @staticmethod
    def _discover_cache_key(cat_key: str, target_sid: str, page: int) -> str:
        return f"{cat_key}|{target_sid}|{int(page)}"

    def _load_discover_cache_locked(self) -> None:
        app_dir = self._resolve_app_dir()
        cache_path = self._discover_cache_path(app_dir)
        sig = _file_sig(cache_path)
        if sig == self._discover_cache_sig:
            return
        self._discover_cache_sig = sig
        entries: dict[str, dict] = {}
        if sig is not None and sig[1] > 0:
            res = durable.read_json(cache_path, expect=dict)
            if isinstance(res.data, dict):
                raw_entries = res.data.get("entries")
                if isinstance(raw_entries, dict):
                    for k, v in raw_entries.items():
                        if isinstance(k, str) and isinstance(v, dict) and isinstance(v.get("items"), list):
                            entries[k] = v
        self._discover_cache_entries = entries

    def _filter_cached_items_for_enabled_locked(self, items: list[dict], target_sid: str) -> list[dict]:
        out: list[dict] = []
        for raw in items:
            if not isinstance(raw, dict):
                continue
            sid = str(raw.get("source_id") or "").strip()
            if target_sid and sid != target_sid:
                continue
            if sid and not self._is_enabled_locked(sid, True):
                continue
            card = dict(raw)
            raw_alts = card.get("alternative_hits")
            if isinstance(raw_alts, list):
                card["alternative_hits"] = [
                    dict(a)
                    for a in raw_alts
                    if isinstance(a, dict) and self._is_enabled_locked(str(a.get("source_id") or ""), True)
                ]
                card["source_count"] = 1 + len(card["alternative_hits"])
            out.append(card)
        return out

    def _read_discover_cache_entry(
        self,
        cat_key: str,
        target_sid: str,
        page: int,
        *,
        allow_stale: bool = False,
    ) -> tuple[list[dict], float] | None:
        self._ensure_loaded()
        key = self._discover_cache_key(cat_key, target_sid, page)
        now = time.time()
        with self._lock:
            self._load_discover_cache_locked()
            entry = self._discover_cache_entries.get(key)
            if not isinstance(entry, dict):
                return None
            raw_ts = entry.get("updated_at")
            if not isinstance(raw_ts, (int, float)) or isinstance(raw_ts, bool):
                return None
            age = max(0.0, now - float(raw_ts))
            if not allow_stale and age > DISCOVER_CACHE_TTL_SECONDS:
                return None
            if allow_stale and age > DISCOVER_CACHE_TTL_SECONDS * 24:
                return None
            raw_items = entry.get("items")
            if not isinstance(raw_items, list) or not raw_items:
                return None
            filtered = self._filter_cached_items_for_enabled_locked(raw_items, target_sid)
            if not filtered:
                return None
            return filtered, age

    def get_cached_category(
        self,
        category_key: str = "all",
        *,
        source_id: str = "",
        page: int = 1,
        allow_stale: bool = False,
    ) -> list[dict] | None:
        """Read warm SWR disk category cache (< 50ms) without making any network requests."""
        raw_cat = (category_key or "all").strip().lower()
        cat_key = raw_cat if raw_cat in CATEGORY_LABELS else normalize_category_key(raw_cat)
        target_sid = self._canonical_source_id(source_id)
        safe_page = max(1, int(page or 1))
        hit = self._read_discover_cache_entry(cat_key, target_sid, safe_page, allow_stale=allow_stale)
        return hit[0] if hit is not None else None

    def _write_discover_cache_entry(
        self,
        cat_key: str,
        target_sid: str,
        page: int,
        items: list[dict],
    ) -> None:
        if not items:
            return
        sanitized: list[dict] = []
        for card in items[:DISCOVER_CACHE_MAX_ITEMS]:
            clean = _sanitize_cache_card(card, include_alts=True)
            if clean is not None:
                sanitized.append(clean)
        if not sanitized:
            return
        key = self._discover_cache_key(cat_key, target_sid, page)
        now = time.time()
        with self._lock:
            self._load_discover_cache_locked()
            self._discover_cache_entries[key] = {
                "updated_at": now,
                "items": sanitized,
            }
            # Trim oldest entries above cap and prune stale entries
            if len(self._discover_cache_entries) > DISCOVER_CACHE_MAX_ENTRIES:
                ordered = sorted(
                    self._discover_cache_entries.items(),
                    key=lambda kv: float(kv[1].get("updated_at") or 0.0),
                    reverse=True,
                )
                self._discover_cache_entries = dict(ordered[:DISCOVER_CACHE_MAX_ENTRIES])
            app_dir = self._resolve_app_dir()
            cache_path = self._discover_cache_path(app_dir)
            payload = {
                "schema": "cozone.ebook-discover-cache.v1",
                "entries": self._discover_cache_entries,
            }
            try:
                durable.atomic_write_json(
                    cache_path,
                    payload,
                    retries=durable.BACKGROUND_RETRIES,
                    max_wait=durable.BACKGROUND_MAX_WAIT,
                )
                self._discover_cache_sig = _file_sig(cache_path)
            except OSError as exc:
                _log.debug("写入分类发现缓存跳过: %s", exc)

    def _schedule_category_swr_refresh(
        self,
        cat_key: str,
        target_sid: str,
        safe_page: int,
        cap_sources: int,
        fast_budget_s: float | None,
    ) -> None:
        key = self._discover_cache_key(cat_key, target_sid, safe_page)
        with self._lock:
            if key in self._bg_refresh_inflight:
                return
            self._bg_refresh_inflight.add(key)

        def _refresh() -> None:
            try:
                self.browse_category(
                    cat_key,
                    source_id=target_sid,
                    page=safe_page,
                    max_sources=cap_sources,
                    fast_budget_s=fast_budget_s,
                    use_cache=False,
                    swr_refresh=False,
                )
            except Exception as exc:
                _log.debug("分类后台 SWR 刷新跳过: %s", exc)
            finally:
                with self._lock:
                    self._bg_refresh_inflight.discard(key)

        threading.Thread(target=_refresh, name="ebook-swr-refresh", daemon=True).start()

    def list_categories(self) -> list[tuple[str, str]]:
        """Return canonical category ``(key, display_label)`` pairs."""
        return list(STANDARD_CATEGORIES)

    def _resolve_source_health_locked(
        self,
        sid: str,
        *,
        enabled: bool,
        preset_latency_ms: int | None,
        now_ts: int | float,
    ) -> dict:
        hl = self._health_state.get(sid)
        if not isinstance(hl, dict):
            hl = {}
        raw_checked = hl.get("checked_at")
        checked_at: int | float | None = (
            raw_checked
            if isinstance(raw_checked, (int, float)) and not isinstance(raw_checked, bool) and raw_checked > 0
            else None
        )
        raw_last_ok = hl.get("last_success_at")
        last_success_at: int | float | None = (
            raw_last_ok
            if isinstance(raw_last_ok, (int, float)) and not isinstance(raw_last_ok, bool) and raw_last_ok > 0
            else None
        )
        raw_lat = hl.get("latency_ms")
        measured_latency: int | None = (
            int(round(raw_lat))
            if isinstance(raw_lat, (int, float)) and not isinstance(raw_lat, bool) and raw_lat >= 0
            else None
        )
        raw_status = str(hl.get("status") or "").strip().lower()
        error = str(hl.get("error") or "")

        if not enabled:
            status = "disabled"
            latency_ms = None
        elif checked_at is None or raw_status not in ("online", "offline", "degraded", "expired"):
            status = "untested"
            latency_ms = None
        elif (now_ts - checked_at) > HEALTH_TTL_SECONDS or raw_status == "expired":
            status = "expired"
            latency_ms = None
        elif raw_status == "offline":
            status = "offline"
            latency_ms = None
        else:
            status = raw_status
            latency_ms = measured_latency

        return {
            "status": status,
            "latency_ms": latency_ms,
            "latency": latency_ms,
            "preset_latency_ms": preset_latency_ms,
            "checked_at": checked_at,
            "last_success_at": last_success_at,
            "error": error,
        }

    def list_sources(self) -> list[dict]:
        """Return status, category count, latency, group, and enabled flag for all sources."""
        self._ensure_loaded()
        out: list[dict] = []
        now_ts = time.time()
        with self._lock:
            for cfg in self._all_legado_configs_locked():
                sid = cfg["source_id"]
                enabled = self._is_enabled_locked(sid, bool(cfg.get("enabled", True)))
                cats = cfg.get("categories") if isinstance(cfg.get("categories"), list) else []
                cat_keys = list(dict.fromkeys(
                    str(c.get("standard_cat") or "literature")
                    for c in cats
                    if isinstance(c, dict)
                ))
                raw_preset = cfg.get("preset_latency_ms", cfg.get("latency_ms"))
                preset_lat = (
                    int(round(raw_preset))
                    if isinstance(raw_preset, (int, float)) and not isinstance(raw_preset, bool) and raw_preset >= 0
                    else None
                )
                resolved = self._resolve_source_health_locked(
                    sid,
                    enabled=enabled,
                    preset_latency_ms=preset_lat,
                    now_ts=now_ts,
                )
                out.append({
                    "source_id": sid,
                    "name": cfg["bookSourceName"],
                    "source_name": cfg["bookSourceName"],
                    "kind": "legado",
                    "group": cfg["bookSourceGroup"],
                    "url": cfg["bookSourceUrl"],
                    "enabled": enabled,
                    "builtin": bool(cfg.get("builtin", False)),
                    "category_count": len(cats),
                    "categories": cat_keys,
                    **resolved,
                    "weight": int(cfg.get("weight", 50)),
                    "formats": list(LEGADO_DEFAULT_FORMATS),
                })

            if self._include_public:
                for sid, disp_name, group, cat_tuple, fmts, _, weight in _PUBLIC_PROVIDER_SPECS:
                    prov = self._public_providers.get(sid)
                    if prov is None:
                        continue
                    enabled = self._is_enabled_locked(sid, True)
                    resolved = self._resolve_source_health_locked(
                        sid,
                        enabled=enabled,
                        preset_latency_ms=None,
                        now_ts=now_ts,
                    )
                    out.append({
                        "source_id": sid,
                        "name": disp_name,
                        "source_name": disp_name,
                        "kind": "public_provider",
                        "group": group,
                        "url": getattr(prov.info, "homepage", ""),
                        "enabled": enabled,
                        "builtin": True,
                        "category_count": len(cat_tuple),
                        "categories": list(cat_tuple),
                        **resolved,
                        "weight": weight,
                        "formats": list(fmts),
                    })

                for sid, (row, prov) in self._opds_providers.items():
                    enabled = self._is_enabled_locked(sid, bool(row.get("enabled", True)))
                    resolved = self._resolve_source_health_locked(
                        sid,
                        enabled=enabled,
                        preset_latency_ms=None,
                        now_ts=now_ts,
                    )
                    out.append({
                        "source_id": sid,
                        "name": prov.info.name,
                        "source_name": prov.info.name,
                        "kind": "opds",
                        "group": "OPDS 订阅源",
                        "url": prov.feed_url,
                        "enabled": enabled,
                        "builtin": False,
                        "category_count": 2,
                        "categories": ["literature", "academic"],
                        **resolved,
                        "weight": 65,
                        "formats": ["EPUB", "PDF"],
                    })
        return out

    def set_source_enabled(self, source_id: str, enabled: bool) -> None:
        """Enable or disable a built-in Legado source, custom Legado source, or public provider."""
        sid = self._canonical_source_id(source_id)
        if not sid:
            raise ValueError("书源 ID 不能为空")
        self._ensure_loaded()
        with self._lock:
            self._enabled_overrides[sid] = bool(enabled)
            self._persist_state_locked()

    def _legado_hit_to_card(self, hit, src_cfg: dict, *, fallback_cat_key: str = "") -> dict | None:
        title = str(getattr(hit, "title", "") or "").strip()
        book_url = str(getattr(hit, "book_url", "") or "").strip()
        if not title or not book_url or _is_noise_title(title):
            return None
        author = str(getattr(hit, "author", "") or "").strip() or "佚名"
        raw_kind = str(getattr(hit, "kind", "") or "").strip()
        if raw_kind:
            cat_key = normalize_category_key(raw_kind)
        elif fallback_cat_key and fallback_cat_key != "all" and fallback_cat_key in CATEGORY_LABELS:
            cat_key = fallback_cat_key
        else:
            cat_key = "literature"
        return {
            "title": title,
            "author": author,
            "category": CATEGORY_LABELS.get(cat_key, raw_kind or "出版名著"),
            "category_key": cat_key,
            "intro": str(getattr(hit, "intro", "") or "").strip(),
            "cover_url": str(getattr(hit, "cover_url", "") or "").strip(),
            "book_url": book_url,
            "source_id": str(src_cfg["source_id"]),
            "source_name": str(src_cfg["bookSourceName"]),
            "formats": list(LEGADO_DEFAULT_FORMATS),
            "kind": "legado",
            "latest_chapter": str(getattr(hit, "latest_chapter", "") or "").strip(),
            "weight": int(src_cfg.get("weight", 50)),
            "alternative_hits": [],
        }

    def _catalog_item_to_card(
        self,
        item: CatalogItem,
        *,
        source_id: str,
        source_name: str,
        default_formats: tuple[str, ...],
        fallback_cat_key: str = "literature",
        weight: int = 70,
    ) -> dict | None:
        if not isinstance(item, CatalogItem) or _is_noise_title(item.title):
            return None
        author = "、".join(item.creators) if item.creators else "佚名"
        if source_id in ("doab_books", "arxiv_books"):
            cat_key = "academic"
        elif source_id == "wikisource_zh" and fallback_cat_key in ("all", "classic"):
            cat_key = "classic"
        elif fallback_cat_key != "all" and fallback_cat_key in CATEGORY_LABELS:
            cat_key = fallback_cat_key
        else:
            cat_key = "literature"
        fmts = [str(f).upper() for f in (item.formats or default_formats) if f]
        if not fmts:
            fmts = ["EPUB"]
        return {
            "title": item.title.strip(),
            "author": author,
            "authors": list(item.creators),
            "category": CATEGORY_LABELS.get(cat_key, "出版名著"),
            "category_key": cat_key,
            "intro": (item.description or "").strip(),
            "cover_url": (item.artwork_url or "").strip(),
            "book_url": (item.source_url or "").strip(),
            "source_id": source_id,
            "source_name": source_name,
            "formats": fmts,
            "kind": "public",
            "item_id": item.item_id,
            "year": item.year,
            "language": item.language,
            "isbn": item.isbn,
            "license": item.license,
            "catalog_item": item.to_dict(),
            "weight": weight,
            "alternative_hits": [],
        }

    def _merge_cards_by_identity(self, cards: list[dict]) -> list[dict]:
        """Deduplicate cards by ``(normalized_title, primary_author)``, attaching ``alternative_hits``."""
        merged_by_key: dict[tuple[str, str], dict] = {}
        ordered_keys: list[tuple[str, str]] = []

        for card in cards:
            key = _dedup_book_key(card.get("title", ""), card.get("author", ""))
            if not key[0]:
                continue
            snapshot = {k: v for k, v in card.items() if k != "alternative_hits"}
            existing = merged_by_key.get(key)
            if existing is None:
                primary = dict(card)
                primary["alternative_hits"] = []
                primary["source_count"] = 1
                merged_by_key[key] = primary
                ordered_keys.append(key)
                continue

            # Backfill cover_url and intro from sibling sources when primary lacks them
            if not existing.get("cover_url") and snapshot.get("cover_url"):
                existing["cover_url"] = snapshot["cover_url"]
            if len(existing.get("intro") or "") < 20 and len(snapshot.get("intro") or "") > len(
                existing.get("intro") or ""
            ):
                existing["intro"] = snapshot["intro"]

            # Avoid adding duplicate alternative hits from the exact same (source_id, book_url)
            same_primary = (
                existing.get("source_id") == snapshot.get("source_id")
                and existing.get("book_url") == snapshot.get("book_url")
            )
            already_alt = any(
                alt.get("source_id") == snapshot.get("source_id")
                and alt.get("book_url") == snapshot.get("book_url")
                for alt in existing["alternative_hits"]
            )
            if not same_primary and not already_alt:
                existing["alternative_hits"].append(snapshot)
                existing["source_count"] = 1 + len(existing["alternative_hits"])

        return [merged_by_key[k] for k in ordered_keys]

    def browse_category(
        self,
        category_key: str = "all",
        *,
        source_id: str = "",
        page: int = 1,
        max_sources: int = 6,
        cancel=None,
        on_partial: Callable[[list[dict], dict[str, int], int, int], None] | None = None,
        fast_budget_s: float | None = None,
        use_cache: bool = True,
        swr_refresh: bool = True,
    ) -> list[dict]:
        """Click-to-browse category discovery without login or search keywords."""
        cancel_fn = _make_cancel_fn(cancel)
        if _is_cancelled(cancel_fn):
            return []

        self._ensure_loaded()
        raw_cat = (category_key or "all").strip().lower()
        cat_key = raw_cat if raw_cat in CATEGORY_LABELS else normalize_category_key(raw_cat)
        target_sid = self._canonical_source_id(source_id)
        safe_page = max(1, int(page or 1))
        cap_sources = max(1, min(int(max_sources or 6), 24))

        # Warm SWR disk cache fast-path (< 50ms) with optional background revalidation
        if use_cache:
            cached_hit = self._read_discover_cache_entry(cat_key, target_sid, safe_page, allow_stale=False)
            if cached_hit is not None:
                cached_items, age_s = cached_hit
                if on_partial is not None and not _is_cancelled(cancel_fn):
                    counts: dict[str, int] = {}
                    for it in cached_items:
                        sid = str(it.get("source_id") or "").strip()
                        if sid:
                            counts[sid] = counts.get(sid, 0) + 1
                    try:
                        on_partial(cached_items, counts, len(counts), len(counts))
                    except Exception as exc:
                        _log.debug("分类缓存 on_partial 回调跳过: %s", exc)
                if swr_refresh and age_s >= DISCOVER_CACHE_REVALIDATE_AFTER_S:
                    self._schedule_category_swr_refresh(cat_key, target_sid, safe_page, cap_sources, fast_budget_s)
                return cached_items

        effective_budget = self._resolve_fast_budget_s(fast_budget_s, default_live_s=FAST_BROWSE_BUDGET_S)
        deadline_mono = (time.monotonic() + effective_budget) if effective_budget is not None else None
        per_source_timeout = FAST_READ_TIMEOUT_S if deadline_mono is not None else 8.0

        legado_tasks: list[tuple[int, dict, str, str]] = []
        with self._lock:
            enabled_legado = [
                cfg
                for cfg in self._all_legado_configs_locked()
                if self._is_enabled_locked(cfg["source_id"], bool(cfg.get("enabled", True)))
                and (not target_sid or cfg["source_id"] == target_sid)
            ]
            enabled_legado.sort(
                key=lambda c: self._source_exec_sort_key_locked(
                    c["source_id"],
                    weight=int(c.get("weight", 50)),
                    preset_latency_ms=c.get("preset_latency_ms", c.get("latency_ms")),
                )
            )

            for idx, cfg in enumerate(enabled_legado):
                cats = cfg.get("categories") if isinstance(cfg.get("categories"), list) else []
                if not cats:
                    continue
                chosen_cat: dict | None = None
                if cat_key == "all":
                    # Spread across genres across top-ranked sources so "全部精选" is diverse
                    chosen_cat = cats[idx % len(cats)] if isinstance(cats[idx % len(cats)], dict) else None
                else:
                    for c in cats:
                        if not isinstance(c, dict):
                            continue
                        sc = str(c.get("standard_cat") or "").strip().lower()
                        if sc == cat_key or normalize_category_key(str(c.get("name") or "")) == cat_key:
                            chosen_cat = c
                            break
                if chosen_cat and str(chosen_cat.get("url") or "").strip():
                    legado_tasks.append((
                        len(legado_tasks),
                        cfg,
                        str(chosen_cat["url"]).strip(),
                        str(chosen_cat.get("standard_cat") or cat_key),
                    ))
                    if len(legado_tasks) >= cap_sources:
                        break

        collected_cards: list[dict] = []
        if legado_tasks:
            workers = min(24, max(1, len(legado_tasks)))
            ordered_results: dict[int, list[dict]] = {}
            source_counts: dict[str, int] = {cfg["source_id"]: 0 for _, cfg, _, _ in legado_tasks}
            wave_cancel_ev = threading.Event()
            effective_cancel = lambda: wave_cancel_ev.is_set() or _is_cancelled(cancel_fn)
            started_at: dict[str, float] = {}
            started_lock = threading.Lock()
            finished_sids: set[str] = set()
            responded_count = 0
            total_tasks = len(legado_tasks)
            last_partial_ts = time.monotonic()
            last_partial_hits = -1
            last_partial_responded = -1
            first_partial_sent = False

            def _interleave_results() -> list[dict]:
                buckets = [ordered_results[i] for i in sorted(ordered_results) if ordered_results[i]]
                interleaved: list[dict] = []
                max_len = max((len(b) for b in buckets), default=0)
                for row_i in range(max_len):
                    for b in buckets:
                        if row_i < len(b):
                            interleaved.append(b[row_i])
                return interleaved

            def _maybe_emit_browse_partial(*, force: bool = False) -> None:
                nonlocal last_partial_ts, last_partial_hits, last_partial_responded, first_partial_sent
                if on_partial is None or _is_cancelled(cancel_fn):
                    return
                now = time.monotonic()
                total_raw_hits = sum(source_counts.values())
                has_new_data = (
                    total_raw_hits != last_partial_hits
                    or responded_count != last_partial_responded
                )
                if not has_new_data and not force:
                    return
                should_emit = force
                if not should_emit and not first_partial_sent and total_raw_hits >= PARTIAL_MIN_FIRST_HITS:
                    should_emit = True
                elif not should_emit and (now - last_partial_ts) >= PARTIAL_EMIT_INTERVAL_S and responded_count > 0:
                    should_emit = True
                if not should_emit:
                    return
                merged_snap = self._merge_cards_by_identity(_interleave_results())
                last_partial_ts = now
                last_partial_hits = total_raw_hits
                last_partial_responded = responded_count
                if merged_snap:
                    first_partial_sent = True
                try:
                    on_partial(merged_snap, dict(source_counts), responded_count, total_tasks)
                except Exception as exc:
                    _log.debug("分类浏览 on_partial 回调跳过: %s", exc)

            def _explore_one(order_idx: int, src_cfg: dict, url: str, std_cat: str) -> tuple[int, str, list[dict]]:
                sid = src_cfg["source_id"]
                if effective_cancel():
                    return order_idx, sid, []
                t_start = time.perf_counter()
                with started_lock:
                    started_at[sid] = t_start
                try:
                    engine = self._make_interactive_legado_engine(
                        src_cfg,
                        cancel_fn=effective_cancel,
                        deadline_mono=deadline_mono,
                    )
                    hits = engine.explore(url, page=safe_page, cancel=effective_cancel, timeout=per_source_timeout)
                    cards: list[dict] = []
                    for h in hits or ():
                        card = self._legado_hit_to_card(h, src_cfg, fallback_cat_key=std_cat)
                        if card is not None:
                            cards.append(card)
                    dt_ms = (time.perf_counter() - t_start) * 1000.0
                    self._record_source_timing(sid, dt_ms, ok=True)
                    return order_idx, sid, cards
                except InterruptedError:
                    return order_idx, sid, []
                except Exception:
                    dt_ms = (time.perf_counter() - t_start) * 1000.0
                    if not _is_cancelled(cancel_fn):
                        self._record_source_timing(sid, dt_ms, ok=False, timed_out=wave_cancel_ev.is_set())
                    raise

            pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ebook-browse")
            try:
                fut_to_meta = {
                    pool.submit(_explore_one, order_idx, cfg, url, std_cat): (order_idx, cfg["source_id"])
                    for order_idx, cfg, url, std_cat in legado_tasks
                }
                pending = set(fut_to_meta.keys())
                while pending:
                    if _is_cancelled(cancel_fn):
                        wave_cancel_ev.set()
                        break
                    if deadline_mono is not None:
                        rem = deadline_mono - time.monotonic()
                        if rem <= 0.0:
                            wave_cancel_ev.set()
                            break
                        wait_slice = min(rem, 0.08)
                    else:
                        wait_slice = 0.12 if cancel_fn is not None else None

                    done_futs, pending = futures_wait(
                        pending,
                        timeout=wait_slice,
                        return_when=FIRST_COMPLETED,
                    )
                    for fut in done_futs:
                        order_idx, sid = fut_to_meta[fut]
                        finished_sids.add(sid)
                        responded_count += 1
                        try:
                            _, _, cards = fut.result()
                            ordered_results[order_idx] = cards
                            source_counts[sid] = len(cards)
                        except Exception as exc:
                            _log.debug("分类浏览单源失败 (%s): %s", sid, exc)
                            ordered_results[order_idx] = []
                            source_counts[sid] = 0
                    if done_futs or responded_count > 0:
                        _maybe_emit_browse_partial(force=False)
                if responded_count > 0 and not first_partial_sent and sum(source_counts.values()) > 0:
                    _maybe_emit_browse_partial(force=True)
            finally:
                wave_cancel_ev.set()
                if deadline_mono is not None and not _is_cancelled(cancel_fn):
                    now_pc = time.perf_counter()
                    with started_lock:
                        unfinished = [
                            (sid, (now_pc - st) * 1000.0)
                            for sid, st in started_at.items()
                            if sid not in finished_sids
                        ]
                    for sid, dt_ms in unfinished:
                        self._record_source_timing(sid, dt_ms, ok=False, timed_out=True)
                pool.shutdown(wait=False, cancel_futures=True)

            # Interleave hits round-robin across top sources so one site never monopolizes page 1
            collected_cards.extend(_interleave_results())

        # Curated public-domain query fallback for classic / academic / literature (or explicit public source_id)
        need_public_fallback = (
            self._include_public
            and not collected_cards
            and (
                cat_key in ("classic", "academic", "literature", "all")
                or target_sid in self._public_providers
                or target_sid in self._opds_providers
            )
        )
        if need_public_fallback and not _is_cancelled(cancel_fn):
            rem_pub = (deadline_mono - time.monotonic()) if deadline_mono is not None else None
            if rem_pub is None or rem_pub >= 0.25:
                collected_cards.extend(
                    self._browse_public_fallback(
                        cat_key,
                        target_sid=target_sid,
                        page=safe_page,
                        max_sources=cap_sources,
                        cancel_fn=cancel_fn,
                        deadline_mono=deadline_mono,
                    )
                )

        merged = self._merge_cards_by_identity(collected_cards)
        if merged and not _is_cancelled(cancel_fn):
            self._write_discover_cache_entry(cat_key, target_sid, safe_page, merged)
        return merged

    def _browse_public_fallback(
        self,
        cat_key: str,
        *,
        target_sid: str,
        page: int,
        max_sources: int,
        cancel_fn,
        deadline_mono: float | None = None,
    ) -> list[dict]:
        spec_by_id = {row[0]: row for row in _PUBLIC_PROVIDER_SPECS}
        queries: list[tuple[str, str]] = []
        with self._lock:
            if target_sid:
                if target_sid in self._public_providers and self._is_enabled_locked(target_sid, True):
                    default_q = spec_by_id[target_sid][5] if target_sid in spec_by_id else "classic"
                    queries.append((target_sid, default_q))
                elif target_sid in self._opds_providers:
                    row, _ = self._opds_providers[target_sid]
                    if self._is_enabled_locked(target_sid, bool(row.get("enabled", True))):
                        queries.append((target_sid, ""))
            else:
                for sid, q in _CURATED_PUBLIC_QUERIES.get(cat_key, ()):
                    if sid in self._public_providers and self._is_enabled_locked(sid, True):
                        queries.append((sid, q))
                        if len(queries) >= max_sources:
                            break

        if not queries:
            return []

        if deadline_mono is not None:
            rem_now = max(0.3, deadline_mono - time.monotonic())
            timeout_s = min(FAST_READ_TIMEOUT_S, rem_now)
        else:
            timeout_s = 4.5 if self._provider_fetch is None else 8.0
        workers = min(8, len(queries))
        results_by_idx: dict[int, list[dict]] = {}
        wave_cancel_ev = threading.Event()
        effective_cancel = lambda: wave_cancel_ev.is_set() or _is_cancelled(cancel_fn)

        def _run_pub(idx: int, sid: str, kw: str) -> tuple[int, list[dict]]:
            if effective_cancel():
                return idx, []
            t_start = time.perf_counter()
            try:
                cards = self._query_single_public_provider(
                    sid,
                    kw,
                    page=page,
                    limit=12,
                    fallback_cat_key=cat_key,
                    timeout=timeout_s,
                    cancel_fn=effective_cancel,
                )
                self._record_source_timing(sid, (time.perf_counter() - t_start) * 1000.0, ok=True)
                return idx, cards
            except Exception:
                if not _is_cancelled(cancel_fn):
                    self._record_source_timing(
                        sid,
                        (time.perf_counter() - t_start) * 1000.0,
                        ok=False,
                        timed_out=wave_cancel_ev.is_set(),
                    )
                raise

        pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ebook-pub-browse")
        try:
            fut_to_idx = {pool.submit(_run_pub, i, sid, kw): i for i, (sid, kw) in enumerate(queries)}
            pending = set(fut_to_idx.keys())
            while pending:
                if _is_cancelled(cancel_fn):
                    wave_cancel_ev.set()
                    break
                if deadline_mono is not None:
                    rem = deadline_mono - time.monotonic()
                    if rem <= 0.0:
                        wave_cancel_ev.set()
                        break
                    wait_slice = min(rem, 0.08)
                else:
                    wait_slice = 0.12 if cancel_fn is not None else None
                done_futs, pending = futures_wait(
                    pending,
                    timeout=wait_slice,
                    return_when=FIRST_COMPLETED,
                )
                for fut in done_futs:
                    try:
                        idx, cards = fut.result()
                        results_by_idx[idx] = cards
                    except Exception as exc:
                        _log.debug("公版分类回退查询跳过: %s", exc)
        finally:
            wave_cancel_ev.set()
            pool.shutdown(wait=False, cancel_futures=True)

        out: list[dict] = []
        for i in sorted(results_by_idx):
            out.extend(results_by_idx[i])
        return out

    def _query_single_public_provider(
        self,
        sid: str,
        query: str,
        *,
        page: int = 1,
        limit: int = 15,
        fallback_cat_key: str = "literature",
        timeout: float = 8.5,
        cancel_fn=None,
    ) -> list[dict]:
        spec_by_id = {row[0]: row for row in _PUBLIC_PROVIDER_SPECS}
        with self._lock:
            prov = self._public_providers.get(sid)
            opds_entry = self._opds_providers.get(sid)

        if prov is not None and sid in spec_by_id:
            _, disp_name, _, _, fmts, _, weight = spec_by_id[sid]
            cursor = ""
            if page > 1:
                if sid == "archive_books":
                    cursor = str(page)
                elif sid == "arxiv_books":
                    cursor = str((page - 1) * limit)
                else:
                    return []
            search_page = prov.search(
                query,
                cursor=cursor,
                limit=limit,
                cancel=cancel_fn,
                timeout=timeout,
                proxy=self._proxy,
            )
            out: list[dict] = []
            for item in getattr(search_page, "items", ()):
                card = self._catalog_item_to_card(
                    item,
                    source_id=sid,
                    source_name=disp_name,
                    default_formats=fmts,
                    fallback_cat_key=fallback_cat_key,
                    weight=weight,
                )
                if card is not None:
                    out.append(card)
            return out

        if opds_entry is not None:
            _, opds_prov = opds_entry
            if page > 1:
                return []
            search_page = opds_prov.search(
                query,
                cursor="",
                limit=limit,
                cancel=cancel_fn,
                timeout=timeout,
                proxy=self._proxy,
            )
            out = []
            for item in getattr(search_page, "items", ()):
                card = self._catalog_item_to_card(
                    item,
                    source_id=sid,
                    source_name=opds_prov.info.name,
                    default_formats=("EPUB", "PDF"),
                    fallback_cat_key=fallback_cat_key,
                    weight=65,
                )
                if card is not None:
                    out.append(card)
            return out

        return []

    def search_all(
        self,
        query: str,
        *,
        source_id: str = "",
        format_pref: str = "",
        page: int = 1,
        max_workers: int = DEFAULT_SEARCH_MAX_WORKERS,
        cancel=None,
        on_partial: Callable[[list[dict], dict[str, int], int, int], None] | None = None,
        fast_budget_s: float | None = None,
    ) -> dict:
        """Fan out search concurrently across enabled Legado sources and public-domain providers."""
        t0 = time.perf_counter()
        cancel_fn = _make_cancel_fn(cancel)
        cleaned_query = " ".join(str(query or "").replace("\x00", "").split())
        if not cleaned_query or any(ord(c) < 32 or ord(c) == 127 for c in cleaned_query) or _is_cancelled(cancel_fn):
            return {"items": [], "source_counts": {}, "elapsed_ms": 0}

        self._ensure_loaded()
        target_sid = self._canonical_source_id(source_id)
        fmt_pref_norm = (format_pref or "").strip().lower().lstrip(".")
        safe_page = max(1, int(page or 1))
        pool_workers = max(1, min(int(max_workers or DEFAULT_SEARCH_MAX_WORKERS), 24))

        effective_budget = self._resolve_fast_budget_s(fast_budget_s, default_live_s=FAST_SEARCH_BUDGET_S)
        deadline_mono = (time.monotonic() + effective_budget) if effective_budget is not None else None
        per_source_timeout = FAST_READ_TIMEOUT_S if deadline_mono is not None else 8.5

        spec_weight_by_id = {row[0]: int(row[6]) for row in _PUBLIC_PROVIDER_SPECS}
        legado_targets: list[dict] = []
        public_targets: list[str] = []

        with self._lock:
            for cfg in self._all_legado_configs_locked():
                sid = cfg["source_id"]
                if target_sid and sid != target_sid:
                    continue
                if not self._is_enabled_locked(sid, bool(cfg.get("enabled", True))):
                    continue
                if not str(cfg.get("searchUrl") or "").strip():
                    continue
                legado_targets.append(cfg)

            if self._include_public:
                for sid, *_ in _PUBLIC_PROVIDER_SPECS:
                    if target_sid and sid != target_sid:
                        continue
                    if sid in self._public_providers and self._is_enabled_locked(sid, True):
                        public_targets.append(sid)
                for sid, (row, _) in self._opds_providers.items():
                    if target_sid and sid != target_sid:
                        continue
                    if self._is_enabled_locked(sid, bool(row.get("enabled", True))):
                        public_targets.append(sid)

            # Rank fast healthy sources first via EMA latency & health state (never delete sources)
            legado_targets.sort(
                key=lambda c: self._source_exec_sort_key_locked(
                    c["source_id"],
                    weight=int(c.get("weight", 50)),
                    preset_latency_ms=c.get("preset_latency_ms", c.get("latency_ms")),
                )
            )
            public_targets.sort(
                key=lambda sid: self._source_exec_sort_key_locked(
                    sid,
                    weight=spec_weight_by_id.get(sid, 65),
                    preset_latency_ms=None,
                    default_ms=1100.0,
                )
            )

        total_tasks = len(legado_targets) + len(public_targets)
        if total_tasks == 0:
            return {
                "items": [],
                "source_counts": {},
                "elapsed_ms": int(round((time.perf_counter() - t0) * 1000)),
            }

        source_counts: dict[str, int] = {
            **{cfg["source_id"]: 0 for cfg in legado_targets},
            **{sid: 0 for sid in public_targets},
        }
        cards_by_source: dict[str, list[dict]] = {}

        # Order raw cards preferring higher-weight sources first so merged primary card comes from best source
        ordered_sids = [
            *(cfg["source_id"] for cfg in sorted(legado_targets, key=lambda c: -int(c.get("weight", 50)))),
            *public_targets,
        ]
        q_norm = _norm_title_key(cleaned_query)

        def _relevance_key(card: dict) -> tuple[int, int, int]:
            t_norm = _norm_title_key(card.get("title", ""))
            a_norm = _norm_author_key(card.get("author", ""))
            if q_norm and t_norm == q_norm:
                tier = 0
            elif q_norm and t_norm.startswith(q_norm):
                tier = 1
            elif q_norm and q_norm in t_norm:
                tier = 2
            elif q_norm and a_norm and q_norm in a_norm:
                tier = 3
            else:
                tier = 4
            return (
                tier,
                -int(card.get("source_count", 1)),
                -int(card.get("weight", 50)),
            )

        def _build_merged_snapshot() -> list[dict]:
            raw_cards: list[dict] = []
            for sid in ordered_sids:
                raw_cards.extend(cards_by_source.get(sid, ()))
            merged_now = self._merge_cards_by_identity(raw_cards)
            if fmt_pref_norm:
                merged_now = self._filter_and_prioritize_format(merged_now, fmt_pref_norm)
            merged_now.sort(key=_relevance_key)
            return merged_now

        # Interleave top public providers into the first wave alongside fastest Legado sources
        scheduled_tasks: list[tuple[str, Any]] = []
        if legado_targets and public_targets:
            lead_legado = legado_targets[: max(1, pool_workers - min(3, len(public_targets)))]
            lead_pub = public_targets[: min(3, len(public_targets))]
            scheduled_tasks.extend(("legado", cfg) for cfg in lead_legado)
            scheduled_tasks.extend(("public", sid) for sid in lead_pub)
            scheduled_tasks.extend(("legado", cfg) for cfg in legado_targets[len(lead_legado) :])
            scheduled_tasks.extend(("public", sid) for sid in public_targets[len(lead_pub) :])
        else:
            scheduled_tasks.extend(("legado", cfg) for cfg in legado_targets)
            scheduled_tasks.extend(("public", sid) for sid in public_targets)

        wave_cancel_ev = threading.Event()
        effective_cancel = lambda: wave_cancel_ev.is_set() or _is_cancelled(cancel_fn)
        started_at: dict[str, float] = {}
        started_lock = threading.Lock()
        finished_sids: set[str] = set()
        responded_count = 0
        last_partial_ts = time.monotonic()
        last_partial_hits = -1
        last_partial_responded = -1
        first_partial_sent = False

        def _maybe_emit_partial(*, force: bool = False) -> None:
            nonlocal last_partial_ts, last_partial_hits, last_partial_responded, first_partial_sent
            if on_partial is None or _is_cancelled(cancel_fn):
                return
            now = time.monotonic()
            total_raw_hits = sum(source_counts.values())
            has_new_data = (
                total_raw_hits != last_partial_hits
                or responded_count != last_partial_responded
            )
            if not has_new_data and not force:
                return
            should_emit = force
            if not should_emit and not first_partial_sent and total_raw_hits >= PARTIAL_MIN_FIRST_HITS:
                should_emit = True
            elif not should_emit and (now - last_partial_ts) >= PARTIAL_EMIT_INTERVAL_S and responded_count > 0:
                should_emit = True
            if not should_emit:
                return
            snap = _build_merged_snapshot()
            last_partial_ts = now
            last_partial_hits = total_raw_hits
            last_partial_responded = responded_count
            if snap:
                first_partial_sent = True
            try:
                on_partial(snap, dict(source_counts), responded_count, total_tasks)
            except Exception as exc:
                _log.debug("并发检索 on_partial 回调跳过: %s", exc)

        def _search_legado(cfg: dict) -> tuple[str, list[dict]]:
            sid = cfg["source_id"]
            if effective_cancel():
                return sid, []
            t_start = time.perf_counter()
            with started_lock:
                started_at[sid] = t_start
            try:
                engine = self._make_interactive_legado_engine(
                    cfg,
                    cancel_fn=effective_cancel,
                    deadline_mono=deadline_mono,
                )
                hits = engine.search(
                    cleaned_query,
                    page=safe_page,
                    cancel=effective_cancel,
                    timeout=per_source_timeout,
                )
                out: list[dict] = []
                for h in hits or ():
                    card = self._legado_hit_to_card(h, cfg)
                    if card is not None:
                        out.append(card)
                self._record_source_timing(sid, (time.perf_counter() - t_start) * 1000.0, ok=True)
                return sid, out
            except InterruptedError:
                return sid, []
            except Exception:
                if not _is_cancelled(cancel_fn):
                    self._record_source_timing(
                        sid,
                        (time.perf_counter() - t_start) * 1000.0,
                        ok=False,
                        timed_out=wave_cancel_ev.is_set(),
                    )
                raise

        def _search_public(sid: str) -> tuple[str, list[dict]]:
            if effective_cancel():
                return sid, []
            t_start = time.perf_counter()
            with started_lock:
                started_at[sid] = t_start
            try:
                rem_to = per_source_timeout
                if deadline_mono is not None:
                    rem_to = min(FAST_READ_TIMEOUT_S, max(0.3, deadline_mono - time.monotonic()))
                out = self._query_single_public_provider(
                    sid,
                    cleaned_query,
                    page=safe_page,
                    limit=15,
                    timeout=rem_to,
                    cancel_fn=effective_cancel,
                )
                self._record_source_timing(sid, (time.perf_counter() - t_start) * 1000.0, ok=True)
                return sid, out
            except Exception:
                if not _is_cancelled(cancel_fn):
                    self._record_source_timing(
                        sid,
                        (time.perf_counter() - t_start) * 1000.0,
                        ok=False,
                        timed_out=wave_cancel_ev.is_set(),
                    )
                raise

        pool = ThreadPoolExecutor(
            max_workers=min(pool_workers, total_tasks),
            thread_name_prefix="ebook-search",
        )
        try:
            fut_to_sid = {}
            for kind, task_payload in scheduled_tasks:
                if kind == "legado":
                    fut_to_sid[pool.submit(_search_legado, task_payload)] = task_payload["source_id"]
                else:
                    fut_to_sid[pool.submit(_search_public, task_payload)] = task_payload

            pending = set(fut_to_sid.keys())
            while pending:
                if _is_cancelled(cancel_fn):
                    wave_cancel_ev.set()
                    break
                if deadline_mono is not None:
                    rem = deadline_mono - time.monotonic()
                    if rem <= 0.0:
                        wave_cancel_ev.set()
                        break
                    wait_slice = min(rem, 0.08)
                else:
                    wait_slice = 0.12 if cancel_fn is not None else None

                done_futs, pending = futures_wait(
                    pending,
                    timeout=wait_slice,
                    return_when=FIRST_COMPLETED,
                )
                for fut in done_futs:
                    sid = fut_to_sid[fut]
                    finished_sids.add(sid)
                    responded_count += 1
                    try:
                        _, cards = fut.result()
                        source_counts[sid] = len(cards)
                        cards_by_source[sid] = cards
                    except Exception as exc:
                        _log.debug("并发检索源 %s 失败: %s", sid, exc)
                        source_counts[sid] = 0
                        cards_by_source[sid] = []
                if done_futs or responded_count > 0:
                    _maybe_emit_partial(force=False)
            if responded_count > 0 and not first_partial_sent and sum(source_counts.values()) > 0:
                _maybe_emit_partial(force=True)
        finally:
            wave_cancel_ev.set()
            if deadline_mono is not None and not _is_cancelled(cancel_fn):
                now_pc = time.perf_counter()
                with started_lock:
                    unfinished = [
                        (sid, (now_pc - st) * 1000.0)
                        for sid, st in started_at.items()
                        if sid not in finished_sids
                    ]
                for sid, dt_ms in unfinished:
                    self._record_source_timing(sid, dt_ms, ok=False, timed_out=True)
            pool.shutdown(wait=False, cancel_futures=True)

        merged = _build_merged_snapshot()
        return {
            "items": merged,
            "source_counts": source_counts,
            "elapsed_ms": int(round((time.perf_counter() - t0) * 1000)),
        }

    @staticmethod
    def _filter_and_prioritize_format(items: list[dict], fmt_pref: str) -> list[dict]:
        target_upper = "在线全本" if fmt_pref in ("online", "stream", "在线", "在线全本") else fmt_pref.upper()
        matched: list[dict] = []
        for item in items:
            fmts_upper = {str(f).upper() for f in (item.get("formats") or ())}
            if target_upper in fmts_upper:
                matched.append(item)
            elif item.get("kind") == "legado" and fmt_pref in ("mobi", "azw3", "md", "html", "fb2"):
                # Legado full-book streams can export offline to all 8 formats
                matched.append(item)
        return matched

    def open_online_session(self, item: dict, store: EbookStore) -> EbookStreamSession:
        """Create an ``EbookStreamSession`` wired with cross-source chapter healing and cover enrichment."""
        if not isinstance(item, dict):
            raise ValueError("打开在线阅读会话需要有效的书籍条目字典")

        self._ensure_loaded()
        from .ebook_legado_engine import LegadoBookHit
        from .ebook_stream_reader import EbookStreamSession

        candidates: list[dict] = [item]
        for alt in item.get("alternative_hits") or ():
            if isinstance(alt, dict):
                candidates.append(alt)

        with self._lock:
            legado_by_id = {cfg["source_id"]: cfg for cfg in self._all_legado_configs_locked()}
            other_enabled_legado = [
                cfg
                for cfg in self._all_legado_configs_locked()
                if self._is_enabled_locked(cfg["source_id"], bool(cfg.get("enabled", True)))
                and str(cfg.get("searchUrl") or "").strip()
            ]

        primary_engine = None
        primary_meta: BookMetadata | None = None
        primary_toc = None
        primary_sid = ""
        primary_book_url = ""
        last_error: Exception | None = None

        # Try primary item first, automatically failing over to alternative_hits if primary site is down
        for cand in candidates:
            sid = str(cand.get("source_id") or cand.get("provider_id") or "").strip()
            book_url = str(cand.get("book_url") or cand.get("source_url") or "").strip()
            cfg = legado_by_id.get(sid)
            if cfg is None or not book_url:
                continue
            engine = self._make_legado_engine(cfg)
            fb_hit = LegadoBookHit(
                source_id=sid,
                source_name=str(cfg["bookSourceName"]),
                title=str(cand.get("title") or item.get("title") or ""),
                author=str(cand.get("author") or item.get("author") or ""),
                book_url=book_url,
                cover_url=str(cand.get("cover_url") or item.get("cover_url") or ""),
                kind=str(cand.get("category") or item.get("category") or ""),
                intro=str(cand.get("intro") or item.get("intro") or ""),
                latest_chapter=str(cand.get("latest_chapter") or ""),
            )
            try:
                meta, toc = engine.fetch_book_info_and_toc(book_url, fallback_hit=fb_hit)
                if toc:
                    primary_engine = engine
                    primary_meta = meta
                    primary_toc = list(toc)
                    primary_sid = sid
                    primary_book_url = book_url
                    break
            except Exception as exc:
                last_error = exc
                _log.warning("书源 %s 获取目录失败，尝试跨源回退: %s", sid, exc)

        # If item had no direct Legado hit (e.g. title card), try discovering across enabled Legado sources
        if primary_engine is None and item.get("title") and other_enabled_legado:
            title_q = str(item["title"]).strip()
            target_key = _dedup_book_key(title_q, str(item.get("author") or ""))
            for cfg in other_enabled_legado[:4]:
                engine = self._make_legado_engine(cfg)
                try:
                    hits = engine.search(title_q, page=1, timeout=6.5)
                    chosen_hit = None
                    for h in hits or ():
                        h_key = _dedup_book_key(h.title, h.author)
                        if h_key[0] == target_key[0] and (
                            not target_key[1] or not h_key[1] or h_key[1] == target_key[1]
                        ):
                            chosen_hit = h
                            break
                    if chosen_hit is not None:
                        meta, toc = engine.fetch_book_info_and_toc(
                            chosen_hit.book_url,
                            fallback_hit=chosen_hit,
                        )
                        if toc:
                            primary_engine = engine
                            primary_meta = meta
                            primary_toc = list(toc)
                            primary_sid = cfg["source_id"]
                            primary_book_url = chosen_hit.book_url
                            break
                except Exception as exc:
                    last_error = exc
                    continue

        if primary_engine is None or primary_meta is None or primary_toc is None:
            if last_error is not None:
                raise ValueError(f"无法打开在线章节目录：{last_error}") from last_error
            raise ValueError("未找到可用的在线章节书源或书籍地址")

        # Enrich metadata with card fields & sibling cover URLs
        best_cover_url = (primary_meta.cover_url or "").strip() or str(item.get("cover_url") or "").strip()
        if not best_cover_url:
            for cand in candidates:
                cu = str(cand.get("cover_url") or "").strip()
                if cu:
                    best_cover_url = cu
                    break

        best_desc = (primary_meta.description or "").strip() or str(item.get("intro") or "").strip()
        raw_cat = (primary_meta.category or "").strip() or str(
            item.get("category_key") or item.get("category") or ""
        ).strip()
        norm_cat = normalize_category_key(raw_cat) if raw_cat else "literature"
        active_cfg = legado_by_id.get(primary_sid, {})

        primary_meta = replace(
            primary_meta,
            title=(primary_meta.title or "").strip() or str(item.get("title") or "未命名书籍"),
            category=norm_cat,
            description=best_desc,
            source_id=primary_sid,
            source_name=(
                (primary_meta.source_name or "").strip()
                or str(active_cfg.get("bookSourceName") or primary_sid)
            ),
            source_url=(primary_meta.source_url or "").strip() or primary_book_url,
            cover_url=best_cover_url,
            format_hint="stream",
        )

        # Lazy memoized cross-source backup engines provider for chapter self-healing
        alt_lock = threading.Lock()
        cached_alt_engines: list | None = None

        def _alternative_engines_fn():
            nonlocal cached_alt_engines
            with alt_lock:
                if cached_alt_engines is not None:
                    return list(cached_alt_engines)

                backups: list = []
                used_sids: set[str] = {primary_sid}

                # 1) Pre-matched alternative_hits from federated search / category browse
                for cand in candidates:
                    sid = str(cand.get("source_id") or "").strip()
                    b_url = str(cand.get("book_url") or "").strip()
                    if not sid or sid in used_sids or not b_url:
                        continue
                    cfg = legado_by_id.get(sid)
                    if cfg is None:
                        continue
                    used_sids.add(sid)
                    eng = self._make_legado_engine(cfg)
                    fb = LegadoBookHit(
                        source_id=sid,
                        source_name=str(cfg["bookSourceName"]),
                        title=primary_meta.title,
                        author=primary_meta.primary_author,
                        book_url=b_url,
                        cover_url=str(cand.get("cover_url") or ""),
                    )
                    try:
                        _, alt_toc = eng.fetch_book_info_and_toc(b_url, fallback_hit=fb, timeout=10.0)
                        if alt_toc:
                            backups.append((eng, list(alt_toc)))
                    except Exception as exc:
                        _log.debug("备用书源 %s 目录加载跳过: %s", sid, exc)

                # 2) On-demand cross-source discovery if fewer than 2 backup mirrors were pre-attached
                if len(backups) < 2 and primary_meta.title:
                    target_k = _dedup_book_key(primary_meta.title, primary_meta.primary_author)
                    for cfg in other_enabled_legado:
                        sid = cfg["source_id"]
                        if sid in used_sids:
                            continue
                        used_sids.add(sid)
                        eng = self._make_legado_engine(cfg)
                        try:
                            hits = eng.search(primary_meta.title, page=1, timeout=6.0)
                            matched = None
                            for h in hits or ():
                                hk = _dedup_book_key(h.title, h.author)
                                if hk[0] == target_k[0] and (
                                    not target_k[1] or not hk[1] or hk[1] == target_k[1]
                                ):
                                    matched = h
                                    break
                            if matched is not None:
                                _, alt_toc = eng.fetch_book_info_and_toc(
                                    matched.book_url,
                                    fallback_hit=matched,
                                    timeout=10.0,
                                )
                                if alt_toc:
                                    backups.append((eng, list(alt_toc)))
                                    if len(backups) >= 3:
                                        break
                        except Exception:
                            continue

                cached_alt_engines = backups
                return list(backups)

        def _fallback_cover_finder(title_arg: object = "", primary_author: str = "") -> bytes:
            if isinstance(title_arg, BookMetadata):
                t_val = title_arg.title
                a_val = title_arg.primary_author
            else:
                t_val = str(title_arg or primary_meta.title)
                a_val = str(primary_author or primary_meta.primary_author)

            # 1) Check pre-matched alternative Legado hits for valid cover bytes
            for cand in candidates:
                cu = str(cand.get("cover_url") or "").strip()
                sid = str(cand.get("source_id") or "").strip()
                if not cu or cu == primary_meta.cover_url:
                    continue
                cfg = legado_by_id.get(sid) or active_cfg
                eng = self._make_legado_engine(cfg) if cfg else primary_engine
                try:
                    raw = eng.fetch_cover_bytes(
                        cu,
                        referer=str(cfg.get("bookSourceUrl") or ""),
                        timeout=5.0,
                    )
                    if raw and len(raw) >= 600:
                        return raw
                except Exception:
                    continue

            # 2) On-demand sibling Legado cover lookup by (title, primary_author)
            if t_val:
                target_k = _dedup_book_key(t_val, a_val)
                for cfg in other_enabled_legado[:3]:
                    if cfg["source_id"] == primary_sid:
                        continue
                    eng = self._make_legado_engine(cfg)
                    try:
                        hits = eng.search(t_val, page=1, timeout=4.5)
                        for h in hits or ():
                            hk = _dedup_book_key(h.title, h.author)
                            if hk[0] == target_k[0] and h.cover_url:
                                raw = eng.fetch_cover_bytes(
                                    h.cover_url,
                                    referer=str(cfg.get("bookSourceUrl") or ""),
                                    timeout=5.0,
                                )
                                if raw and len(raw) >= 600:
                                    return raw
                    except Exception:
                        continue
            return b""

        session = self._construct_stream_session(
            EbookStreamSession,
            engine=primary_engine,
            toc=primary_toc,
            meta=primary_meta,
            store=store,
            alternative_engines_fn=_alternative_engines_fn,
            fallback_cover_finder=_fallback_cover_finder,
        )
        ensure_fn = getattr(session, "ensure_registered", None)
        if callable(ensure_fn):
            ensure_fn()

        try:
            from .ebook_stream_reader import resolve_and_cache_cover

            resolve_and_cache_cover(
                session.metadata,
                engine=primary_engine,
                fallback_cover_finder=_fallback_cover_finder,
                store=store,
                proxy=self._proxy,
                fetch_fn=self._fetch_fn,
                timeout=4.5,
            )
        except Exception as exc:
            _log.debug("会话启动封面异步补全跳过: %s", exc)
        return session

    def _construct_stream_session(
        self,
        session_cls,
        *,
        engine,
        toc,
        meta: BookMetadata,
        store: EbookStore,
        alternative_engines_fn,
        fallback_cover_finder,
    ):
        """Bind parameters cleanly onto ``EbookStreamSession.__init__`` via inspect.signature."""
        sig = inspect.signature(session_cls.__init__)
        params = [p for name, p in sig.parameters.items() if name != "self"]
        param_names = {p.name for p in params}
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)

        alias_groups = (
            (("engine", "primary_engine", "source_engine"), engine),
            (("toc", "chapters", "chapter_refs"), toc),
            (("metadata", "meta", "book_meta"), meta),
            (("store", "ebook_store"), store),
            (("alternative_engines_fn", "alt_engines_fn", "backup_engines_fn"), alternative_engines_fn),
            (("fallback_cover_finder", "cover_finder"), fallback_cover_finder),
            (("proxy",), self._proxy),
        )
        kwargs = {}
        for names, value in alias_groups:
            for candidate_name in names:
                if candidate_name in param_names:
                    kwargs[candidate_name] = value
                    break
            else:
                if has_var_kw and names[0] in ("alternative_engines_fn", "fallback_cover_finder"):
                    kwargs[names[0]] = value
        return session_cls(**kwargs)

    def download_public_ebook(
        self,
        item: dict,
        store: EbookStore,
        *,
        format_pref: str = "",
        progress_cb=None,
        cancel=None,
    ) -> tuple[str, Path]:
        """Resolve public-domain ``DownloadOption`` and download via ``download_whole_file_book``."""
        cancel_fn = _make_cancel_fn(cancel)
        self._ensure_loaded()
        sid = self._canonical_source_id(str(item.get("source_id") or ""))
        raw_cat_item = item.get("catalog_item")
        if isinstance(raw_cat_item, dict):
            cat_item = CatalogItem.from_dict(raw_cat_item)
        else:
            cat_item = CatalogItem(
                provider_id=sid,
                item_id=str(item.get("item_id") or item.get("book_url") or item.get("title") or "item"),
                kind="ebooks",
                title=str(item.get("title") or "未命名书籍"),
                creators=tuple(item.get("authors") or ()),
                source_url=str(item.get("book_url") or ""),
                artwork_url=str(item.get("cover_url") or ""),
            )

        with self._lock:
            prov = self._public_providers.get(sid)
            if prov is None and sid in self._opds_providers:
                _, prov = self._opds_providers[sid]
        if prov is None:
            raise ValueError(f"未找到公开书源提供器: {sid}")

        options = prov.detail(cat_item, cancel=cancel_fn, timeout=15.0, proxy=self._proxy)
        public_opts = [
            opt
            for opt in (options or ())
            if getattr(opt, "availability", "") == "public" and getattr(opt, "url", "")
        ]
        if not public_opts:
            note = getattr(options[0], "note", "") if options else ""
            raise ValueError(note or "该公开书目当前没有可直接下载的开放文件")

        pref = (format_pref or "").strip().lower().lstrip(".")
        order = {"epub": 0, "pdf": 1, "azw3": 2, "mobi": 3, "txt": 4}
        public_opts.sort(
            key=lambda o: (
                0 if (pref and str(o.format or "").lower().lstrip(".") == pref) else 1,
                order.get(str(o.format or "").lower().lstrip("."), 9),
                0 if getattr(o, "is_original", True) else 1,
            )
        )
        chosen = public_opts[0]
        fmt = str(chosen.format or "epub").lower().lstrip(".")
        if fmt == "kepub.epub":
            fmt = "epub"

        from .ebook_stream_reader import download_whole_file_book

        meta = BookMetadata(
            title=cat_item.title,
            authors=cat_item.creators,
            isbn=cat_item.isbn,
            language=cat_item.language or "zh",
            pub_year=cat_item.year[:4] if cat_item.year else "",
            category=str(item.get("category_key") or "literature"),
            description=cat_item.description,
            source_id=sid,
            source_name=str(item.get("source_name") or sid),
            source_url=chosen.source_url or cat_item.source_url,
            cover_url=cat_item.artwork_url,
            format_hint=fmt,
        )
        return download_whole_file_book(
            chosen.url,
            meta,
            store,
            fmt=fmt,
            referer=chosen.source_url or cat_item.source_url,
            proxy=self._proxy,
            progress_cb=progress_cb,
            cancel=cancel_fn,
            fetch_fn=self._fetch_fn,
        )

    def probe_sources_health(
        self,
        source_ids: list[str] | None = None,
        *,
        max_workers: int = 12,
        cancel=None,
    ) -> dict[str, dict]:
        """Concurrently probe latency and availability across Legado and public-domain sources."""
        cancel_fn = _make_cancel_fn(cancel)
        self._ensure_loaded()
        wanted = (
            {self._canonical_source_id(s) for s in source_ids if isinstance(s, str) and s.strip()}
            if source_ids is not None
            else None
        )

        legado_list: list[dict] = []
        pub_list: list[tuple[str, str]] = []
        spec_by_id = {row[0]: row for row in _PUBLIC_PROVIDER_SPECS}

        with self._lock:
            for cfg in self._all_legado_configs_locked():
                sid = cfg["source_id"]
                if wanted is not None and sid not in wanted:
                    continue
                legado_list.append(cfg)

            if self._include_public:
                for sid, _, _, _, _, probe_q, _ in _PUBLIC_PROVIDER_SPECS:
                    if wanted is not None and sid not in wanted:
                        continue
                    if sid in self._public_providers:
                        pub_list.append((sid, probe_q))
                for sid in self._opds_providers:
                    if wanted is not None and sid not in wanted:
                        continue
                    pub_list.append((sid, ""))

        total = len(legado_list) + len(pub_list)
        if total == 0 or _is_cancelled(cancel_fn):
            return {}

        workers = max(1, min(int(max_workers or 12), 24, total))
        reports: dict[str, dict] = {}

        def _probe_legado(cfg: dict) -> tuple[str, dict]:
            sid = cfg["source_id"]
            t0 = time.perf_counter()
            if _is_cancelled(cancel_fn):
                return sid, {
                    "source_id": sid,
                    "name": cfg["bookSourceName"],
                    "ok": False,
                    "status": "cancelled",
                    "latency_ms": None,
                    "sample_count": 0,
                    "error": "探测已取消",
                    "checked_at": time.time(),
                }
            engine = self._make_legado_engine(cfg)
            cats = cfg.get("categories") if isinstance(cfg.get("categories"), list) else []
            try:
                if cats and isinstance(cats[0], dict) and str(cats[0].get("url") or "").strip():
                    hits = engine.explore(str(cats[0]["url"]).strip(), page=1, cancel=cancel_fn, timeout=5.5)
                else:
                    hits = engine.search("小说", page=1, cancel=cancel_fn, timeout=5.5)
                dt_ms = int(round((time.perf_counter() - t0) * 1000))
                count = len(hits or ())
                ok = count > 0
                return sid, {
                    "source_id": sid,
                    "name": cfg["bookSourceName"],
                    "ok": ok,
                    "status": "online" if ok else "degraded",
                    "latency_ms": dt_ms,
                    "sample_count": count,
                    "error": "" if ok else "书源响应为空",
                    "checked_at": time.time(),
                }
            except Exception as exc:
                return sid, {
                    "source_id": sid,
                    "name": cfg["bookSourceName"],
                    "ok": False,
                    "status": "offline",
                    "latency_ms": None,
                    "sample_count": 0,
                    "error": str(exc)[:200],
                    "checked_at": time.time(),
                }

        def _probe_public(sid: str, probe_q: str) -> tuple[str, dict]:
            t0 = time.perf_counter()
            disp_name = spec_by_id[sid][1] if sid in spec_by_id else sid
            if _is_cancelled(cancel_fn):
                return sid, {
                    "source_id": sid,
                    "name": disp_name,
                    "ok": False,
                    "status": "cancelled",
                    "latency_ms": None,
                    "sample_count": 0,
                    "error": "探测已取消",
                    "checked_at": time.time(),
                }
            try:
                cards = self._query_single_public_provider(
                    sid,
                    probe_q,
                    page=1,
                    limit=2,
                    timeout=5.5,
                    cancel_fn=cancel_fn,
                )
                dt_ms = int(round((time.perf_counter() - t0) * 1000))
                count = len(cards)
                return sid, {
                    "source_id": sid,
                    "name": disp_name,
                    "ok": True,
                    "status": "online",
                    "latency_ms": dt_ms,
                    "sample_count": count,
                    "error": "",
                    "checked_at": time.time(),
                }
            except Exception as exc:
                return sid, {
                    "source_id": sid,
                    "name": disp_name,
                    "ok": False,
                    "status": "offline",
                    "latency_ms": None,
                    "sample_count": 0,
                    "error": str(exc)[:200],
                    "checked_at": time.time(),
                }

        pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ebook-probe")
        try:
            futs = [pool.submit(_probe_legado, cfg) for cfg in legado_list]
            futs.extend(pool.submit(_probe_public, sid, pq) for sid, pq in pub_list)
            pending = set(futs)
            while pending:
                if _is_cancelled(cancel_fn):
                    break
                wait_slice = 0.12 if cancel_fn is not None else None
                done_futs, pending = futures_wait(
                    pending,
                    timeout=wait_slice,
                    return_when=FIRST_COMPLETED,
                )
                for fut in done_futs:
                    try:
                        sid, report = fut.result()
                        reports[sid] = report
                    except Exception as exc:
                        _log.debug("探活任务异常: %s", exc)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

        if reports:
            with self._lock:
                for sid, rep in reports.items():
                    if rep.get("status") != "cancelled":
                        prev = self._health_state.get(sid)
                        prev_last_ok = prev.get("last_success_at") if isinstance(prev, dict) else None
                        is_online = rep.get("status") == "online"
                        last_success_at = rep["checked_at"] if is_online else prev_last_ok
                        measured_lat = rep["latency_ms"] if rep.get("status") in ("online", "degraded") else None
                        rep["latency_ms"] = measured_lat
                        rep["last_success_at"] = last_success_at
                        self._health_state[sid] = {
                            "status": rep["status"],
                            "latency_ms": measured_lat,
                            "ok": bool(rep["ok"]),
                            "checked_at": rep["checked_at"],
                            "last_success_at": last_success_at,
                            "error": str(rep.get("error") or ""),
                        }
                try:
                    self._persist_state_locked()
                except OSError as exc:
                    _log.debug("保存探活状态失败: %s", exc)

        return reports

    def import_legado_sources_json(self, raw_text: str) -> dict:
        """Validate declarative Legado JSON rules (rejecting login/JS/unsafe entries) and persist."""
        if not isinstance(raw_text, str) or not raw_text.strip():
            raise ValueError("书源 JSON 内容不能为空")
        raw_bytes = raw_text.encode("utf-8", errors="surrogatepass")
        if len(raw_bytes) > MAX_CUSTOM_IMPORT_BYTES:
            raise ValueError("书源 JSON 超过 4 MB 大小上限")

        try:
            parsed = json.loads(
                raw_text.lstrip("\ufeff"),
                parse_constant=lambda _: (_ for _ in ()).throw(ValueError("JSON 包含非有限数值")),
            )
        except ValueError as exc:
            raise ValueError(f"书源 JSON 解析失败：{exc}") from exc

        entries = _extract_raw_source_list(parsed)
        if not entries:
            raise ValueError("未在 JSON 中找到有效的书源对象或数组")
        if len(entries) > MAX_CUSTOM_SOURCES:
            raise ValueError(f"单次导入书源数量不能超过 {MAX_CUSTOM_SOURCES} 条")

        accepted: list[dict] = []
        rejected: list[dict] = []
        batch_seen_ids: set[str] = set()

        for entry in entries:
            norm, reason = _normalize_legado_entry(entry, builtin=False, strict=True)
            if norm is None:
                raw_name = str(entry.get("bookSourceName") or "") if isinstance(entry, dict) else ""
                raw_url = str(entry.get("bookSourceUrl") or "") if isinstance(entry, dict) else ""
                rejected.append({
                    "name": raw_name[:128],
                    "url": raw_url[:256],
                    "reason": reason,
                })
                continue
            sid = norm["source_id"]
            if sid in batch_seen_ids:
                continue
            batch_seen_ids.add(sid)
            accepted.append(norm)

        self._ensure_loaded()
        with self._lock:
            app_dir = self._resolve_app_dir()
            custom_path = self._custom_sources_path(app_dir)

            # Merge by source_id & base URL, preserving existing entries not overwritten
            by_id: dict[str, dict] = {row["source_id"]: row for row in self._custom_legado}
            url_to_id: dict[str, str] = {
                row["bookSourceUrl"].rstrip("/").lower(): row["source_id"]
                for row in self._custom_legado
            }
            for row in accepted:
                norm_u = row["bookSourceUrl"].rstrip("/").lower()
                old_id = url_to_id.get(norm_u)
                if old_id and old_id != row["source_id"]:
                    by_id.pop(old_id, None)
                by_id[row["source_id"]] = row
                url_to_id[norm_u] = row["source_id"]

            if len(by_id) > MAX_CUSTOM_SOURCES:
                raise ValueError(f"自定义书源总数超出上限 ({MAX_CUSTOM_SOURCES} 条)")

            merged_list = list(by_id.values())
            if accepted or custom_path.exists():
                durable.atomic_write_text(
                    custom_path,
                    json.dumps(merged_list, ensure_ascii=False, indent=2),
                    retries=durable.BACKGROUND_RETRIES,
                    max_wait=durable.BACKGROUND_MAX_WAIT,
                )
            self._custom_legado = merged_list
            self._custom_sig = _file_sig(custom_path)

        return {
            "imported_count": len(accepted),
            "rejected_count": len(rejected),
            "total_custom_count": len(merged_list),
            "imported_ids": [row["source_id"] for row in accepted],
            "rejected": rejected,
        }

    def remove_custom_source(self, source_id: str) -> bool:
        """Remove a user-imported custom Legado source by ``source_id``."""
        sid = (source_id or "").strip()
        if not sid:
            return False
        self._ensure_loaded()
        with self._lock:
            remaining = [row for row in self._custom_legado if row["source_id"] != sid]
            if len(remaining) == len(self._custom_legado):
                return False
            app_dir = self._resolve_app_dir()
            custom_path = self._custom_sources_path(app_dir)
            durable.atomic_write_text(
                custom_path,
                json.dumps(remaining, ensure_ascii=False, indent=2),
                retries=durable.BACKGROUND_RETRIES,
                max_wait=durable.BACKGROUND_MAX_WAIT,
            )
            self._custom_legado = remaining
            self._custom_sig = _file_sig(custom_path)
            self._enabled_overrides.pop(sid, None)
            self._health_state.pop(sid, None)
            self._persist_state_locked()
            return True


_HUB_LOCK = threading.Lock()
_SHARED_HUBS: dict[str, EbookHubService] = {}


def shared_ebook_hub() -> EbookHubService:
    """Return a shared ``EbookHubService`` instance scoped to the active ``settings.app_dir()``."""
    key = os.path.normcase(os.path.abspath(os.fspath(settings.app_dir())))
    with _HUB_LOCK:
        hub = _SHARED_HUBS.get(key)
        if hub is None:
            hub = EbookHubService()
            _SHARED_HUBS[key] = hub
        return hub


__all__ = [
    "EbookHubService",
    "LEGADO_DEFAULT_FORMATS",
    "MAX_CUSTOM_IMPORT_BYTES",
    "MAX_CUSTOM_SOURCES",
    "shared_ebook_hub",
]
