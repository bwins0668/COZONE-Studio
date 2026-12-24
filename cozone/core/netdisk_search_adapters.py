"""Multi-channel search adapters & link validity checker for the 6 netdisks + BT."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import html
from html.parser import HTMLParser
import ipaddress
import json
import logging
import os
import re
import time
from typing import TYPE_CHECKING, Callable, Iterable
from urllib.parse import parse_qs, parse_qsl, quote, unquote, urlencode, urljoin, urlsplit, urlunsplit
import xml.etree.ElementTree as ET

if TYPE_CHECKING:
    from .netdisk_source_health import NetdiskSourceCircuitBreaker

import requests

_log = logging.getLogger(__name__)

from ..engines.netdisk import pwd_from_query, text_pwd
from .netdisk_search_models import (
    ALL_NETDISK_FILTER_PLATFORMS,
    ALL_SEARCH_PLATFORMS,
    PLATFORM_TO_PANSEARCH_TYPE,
    PLATFORM_TO_PANSOU_TYPE,
    VALIDITY_UNKNOWN,
    NetdiskHit,
    NetdiskSource,
    format_size_compact,
    merge_netdisk_hits,
    normalize_date_text,
    normalize_platform,
    parse_size_bytes,
)
from .netdisk_source_health import (
    DEAD_SOURCE_COOLDOWN_SECS,
    NetdiskSourceCircuitBreaker,
    is_dead_source_error,
)
from .share_probe import probe_netdisk_hit

_EXPLICIT_SIZE_RE = re.compile(
    r"(?:大小|体积|容量|文件大小|软件大小|资源大小|Size)\s*[:：]\s*([0-9]+(?:\.[0-9]+)?\s*(?:bytes?|B|KB|MB|GB|TB|KiB|MiB|GiB|TiB|[KMGT]))",
    re.I,
)
_BRACKET_SIZE_RE = re.compile(
    r"[\[【(（]\s*([0-9]+(?:\.[0-9]+)?\s*(?:bytes?|KB|MB|GB|TB|KiB|MiB|GiB|TiB|[KMGT]))\s*[\]】)）]",
    re.I,
)
_HTML_PUBDATE_RE = re.compile(
    r'(?:property=["\']article:(?:published|modified)_time["\'][^>]+content=["\']([^"\']+)["\']|'
    r'<time[^>]+datetime=["\']([^"\']+)["\']|'
    r'(?:发布时间|更新时间|发布日期|更新日期)\s*[:：]\s*((?:19|20)\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?:\s+\d{1,2}:\d{2})?))',
    re.I,
)


def _extract_size_hint(*texts: str) -> str:
    for raw in texts:
        s = raw or ""
        if not s:
            continue
        for pat in (_EXPLICIT_SIZE_RE, _BRACKET_SIZE_RE):
            m = pat.search(s)
            if m:
                cand = m.group(1).strip()
                if parse_size_bytes(cand) is not None:
                    return cand[:48]
    return ""


def _extract_html_date(html_text: str) -> str:
    m = _HTML_PUBDATE_RE.search(html_text or "")
    if not m:
        return ""
    for grp in m.groups():
        if grp:
            return _clean_dt(grp)
    return ""

_MAX_BODY_BYTES = 2 * 1024 * 1024
_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)

_URL_RE = re.compile(r"https?://[^\s<>\"'`\u3000\uff0c\u3002\uff1b\uff08\uff09\u3010\u3011]+", re.I)
_MAGNET_RE = re.compile(r"magnet:\?[^\s<>\"'`\u3000\uff0c\u3002\uff1b\uff09\u3011]+", re.I)
_LANZOU_URL_RE = re.compile(
    r"https?://[a-z0-9.-]*(?:lanzou[a-z]?|lanzn|woozooo)\.(?:com|cn|net)/[A-Za-z0-9_./?=&%-]+(?:#[^\s<>\"'`\u3000\uff0c\uff0c\u3002\uff1b\uff09\u3011]+)?",
    re.I,
)
_NEXT_DATA_RE = re.compile(r'<script\s+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>', re.I | re.S)
_HREF_RE = re.compile(r'href=["\'](https?://[^"\']+|magnet:\?[^"\']+)["\']', re.I)
_HTML_TAG_RE = re.compile(r"<[^>]+>")


_JUNK_ASSET_RE = re.compile(
    r"(?:favicon\.ico|qr(?:code)?\.(?:png|jpg|webp|svg)|\.(?:png|jpe?g|gif|webp|svg|ico|css|js)(?:\?|$))",
    re.I,
)
_HTTPS_UPGRADE_HOSTS: frozenset[str] = frozenset({
    "pan.baidu.com",
    "yun.baidu.com",
    "pan.quark.cn",
    "drive.uc.cn",
    "fast.uc.cn",
    "www.alipan.com",
    "alipan.com",
    "www.aliyundrive.com",
    "aliyundrive.com",
    "pan.xunlei.com",
    "www.123pan.com",
    "123pan.com",
    "www.123pan.cn",
    "123pan.cn",
    "www.123684.com",
    "123684.com",
    "www.123865.com",
    "123865.com",
    "www.123912.com",
    "123912.com",
    "www.123592.com",
    "123592.com",
    "caiyun.139.com",
    "yun.139.com",
    "cloud.189.cn",
})
_META_CHARSET_RE = re.compile(rb'<meta[^>]+charset=["\']?\s*([a-zA-Z0-9_-]{2,24})', re.I)


def decode_html_bytes(raw: bytes, content_type: str = "", resp_encoding: str | None = None) -> str:
    """Decode domestic HTML/JSON responses accurately, avoiding ISO-8859-1 mojibake on GBK/UTF-8 pages."""
    if not raw:
        return ""
    ct_low = (content_type or "").lower()
    if "charset=" in ct_low:
        cs = ct_low.split("charset=", 1)[1].split(";", 1)[0].strip(" \"'")
        if cs:
            try:
                return raw.decode("gb18030" if cs in ("gb2312", "gbk") else cs, errors="replace")
            except LookupError:
                pass
    meta_m = _META_CHARSET_RE.search(raw[:4096])
    if meta_m:
        cs = meta_m.group(1).decode("ascii", errors="ignore").strip().lower()
        if cs:
            try:
                return raw.decode("gb18030" if cs in ("gb2312", "gbk") else cs, errors="replace")
            except LookupError:
                pass
    if resp_encoding and resp_encoding.lower() not in ("iso-8859-1", "latin-1", "latin1", "ascii"):
        try:
            return raw.decode("gb18030" if resp_encoding.lower() in ("gb2312", "gbk") else resp_encoding, errors="replace")
        except LookupError:
            pass
    try:
        return raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return raw.decode("gb18030", errors="replace")


def heal_redirected_endpoint(template: str, request_url: str, final_url: str) -> str:
    """Rewrite origin of *template* only when a search request migrated cleanly across domains/HTTP->HTTPS."""
    t = (template or "").strip()
    if not t or not final_url or _is_private_or_loopback_host(final_url):
        return ""
    rsp = urlsplit(request_url)
    fsp = urlsplit(final_url)
    tsp = urlsplit(t)
    if fsp.scheme not in ("http", "https") or not fsp.netloc or not tsp.netloc:
        return ""
    if (fsp.scheme, fsp.netloc.lower()) == (tsp.scheme.lower(), tsp.netloc.lower()):
        return ""
    # Do not overwrite search template if server bounced to an external auth/error/root landing host
    if rsp.path and fsp.path and fsp.path.rstrip("/") != rsp.path.rstrip("/") and "{keyword}" not in t:
        return ""
    return f"{fsp.scheme}://{fsp.netloc}{tsp.path}{('?' + tsp.query) if tsp.query else ''}"


_CODE_QUERY_KEYS: frozenset[str] = frozenset({
    "pwd", "p", "code", "pass", "passcode", "password", "extract_code", "access_code", "提取码", "密码", "访问码",
})
_NON_CODE_TOKENS: frozenset[str] = frozenset({
    "top", "home", "list", "main", "share", "index", "content", "comments",
    "footer", "header", "download", "null", "none", "void", "http", "https", "undefined",
    "html", "htm", "json", "true", "false",
})
_SHARE_CODE_VALID_RE = re.compile(r"^[A-Za-z0-9]{3,16}$")
_HASH_LABELED_CODE_RE = re.compile(
    r"^(?:(?:提取码|访问码|提取密码|访问密码|分享密码|取件码|提取|密码|口令)\s*[:：=\s]*|"
    r"(?:pwd|code|pass|passcode|password|p)\s*[:：=\s]+)"
    r"([A-Za-z0-9]{3,16})$",
    re.I,
)
_HASH_BARE_CODE_RE = re.compile(r"^([A-Za-z0-9]{4,8})$")
_PROSE_HASH_CODE_RE = re.compile(
    r"#\s*(?:提取码|访问码|提取密码|访问密码|分享密码|取件码|密码|口令|pwd|code)\s*(?:为|是)?\s*[:：=\s]*([A-Za-z0-9]{3,16})(?![A-Za-z0-9/])",
    re.I,
)
_EXTENDED_PROSE_CODE_RE = re.compile(
    r"(?<!解压)(?<!压缩)(?<!压缩包)(?<!解压缩)"
    r"(?<!unpack_)(?<!unpack-)(?<!unpack )"
    r"(?<!unzip_)(?<!unzip-)(?<!unzip )"
    r"(?<!archive_)(?<!archive-)(?<!archive )"
    r"(?<![A-Za-z0-9_])"
    r"(?:提取码|访问码|提取密码|访问密码|分享密码|网盘密码|取件码|提取|密码|口令|pwd|passcode|code)"
    r"(?:/(?:提取码|访问码|密码|口令))?"
    r"\s*(?:为|是)?\s*(?:[:：=\s]\s*|[\[【(（]\s*)([A-Za-z0-9]{3,12})(?![A-Za-z0-9/])",
    re.I,
)
_NO_CODE_HINT_RE = re.compile(r"(?:无需|免|没有|无|不需|不需要)\s*(?:提取码|访问码|密码|口令)")


def normalize_share_code(raw: str) -> str:
    """Normalize a raw share extraction code, stripping labels and rejecting invalid placeholders."""
    s = html.unescape(str(raw or "")).strip()
    if not s:
        return ""
    s = s.lstrip("#").strip()
    m = _HASH_LABELED_CODE_RE.fullmatch(s)
    if m:
        s = m.group(1)
    s = s.strip(".,;:!?)]}》】）'\"\u3000\uff0c\uff1b\uff1a")
    if not _SHARE_CODE_VALID_RE.fullmatch(s):
        return ""
    if s.lower() in _NON_CODE_TOKENS:
        return ""
    return s[:32]


def extract_share_code(url: str, context: str = "") -> str:
    """Extract share extraction code from query (?pwd=/?p=/?code=), #提取码/#pwd= fragment, SPA hash query, or prose."""
    raw_url = html.unescape(str(url or "")).strip()
    if raw_url:
        try:
            sp = urlsplit(raw_url)
            for k, v in parse_qsl(sp.query, keep_blank_values=False):
                if k.strip().lower() in _CODE_QUERY_KEYS:
                    cand = normalize_share_code(v)
                    if cand:
                        return cand
            frag = unquote((sp.fragment or "").strip())
            if frag:
                if frag.startswith("/") and "?" in frag:
                    _route, frag_q = frag.split("?", 1)
                    for k, v in parse_qsl(frag_q, keep_blank_values=False):
                        if k.strip().lower() in _CODE_QUERY_KEYS:
                            cand = normalize_share_code(v)
                            if cand:
                                return cand
                m_lbl = _HASH_LABELED_CODE_RE.fullmatch(frag)
                if m_lbl:
                    cand = normalize_share_code(m_lbl.group(1))
                    if cand:
                        return cand
                m_bare = _HASH_BARE_CODE_RE.fullmatch(frag)
                if m_bare:
                    cand = normalize_share_code(m_bare.group(1))
                    if cand:
                        return cand
        except ValueError as exc:
            _log.debug("netdisk_adapters: malformed share url during code extraction: %s", exc)
        cand = normalize_share_code(pwd_from_query(raw_url) or "")
        if cand:
            return cand
    if context:
        ctx_str = str(context)
        m_hash = _PROSE_HASH_CODE_RE.search(ctx_str)
        if m_hash:
            cand = normalize_share_code(m_hash.group(1))
            if cand:
                return cand
        cand = normalize_share_code(text_pwd(ctx_str) or "")
        if cand:
            return cand
        m_ext = _EXTENDED_PROSE_CODE_RE.search(ctx_str)
        if m_ext:
            cand = normalize_share_code(m_ext.group(1))
            if cand:
                return cand
    return ""


def strip_code_fragment(url: str) -> str:
    """Remove extraction-code fragments (#提取码:xxxx / #pwd=xxxx / #xxxx) while preserving SPA routes like #/list/share."""
    raw = str(url or "").strip()
    if not raw or "#" not in raw:
        return raw
    try:
        sp = urlsplit(raw)
    except ValueError:
        return raw.rstrip("#")
    frag = (sp.fragment or "").strip()
    if not frag:
        return urlunsplit((sp.scheme, sp.netloc, sp.path, sp.query, ""))
    dec_frag = unquote(frag).strip()
    if dec_frag.startswith("/") and "?" in dec_frag:
        route_part, frag_q = dec_frag.split("?", 1)
        kept = [(k, v) for k, v in parse_qsl(frag_q, keep_blank_values=True) if k.strip().lower() not in _CODE_QUERY_KEYS]
        new_frag = f"{route_part}?{urlencode(kept)}" if kept else route_part
        return urlunsplit((sp.scheme, sp.netloc, sp.path, sp.query, new_frag))
    if _HASH_LABELED_CODE_RE.fullmatch(dec_frag):
        return urlunsplit((sp.scheme, sp.netloc, sp.path, sp.query, ""))
    m_bare = _HASH_BARE_CODE_RE.fullmatch(dec_frag)
    if m_bare and normalize_share_code(m_bare.group(1)):
        return urlunsplit((sp.scheme, sp.netloc, sp.path, sp.query, ""))
    return raw


def _clean_share_url(raw: str) -> str:
    s = html.unescape((raw or "").replace("\u200b", "").replace("\ufeff", "").replace("\xa0", "")).strip()
    s = s.rstrip(".,;:!?)]}》】）'\"#\u3000\uff0c\uff1b\uff1a")
    if not s or _JUNK_ASSET_RE.search(s):
        return ""
    sp = urlsplit(s)
    host = (sp.hostname or "").lower()
    if sp.scheme == "http" and host in _HTTPS_UPGRADE_HOSTS:
        s = "https://" + s[7:]
    return s


def _clean_url_and_code(
    raw_url: str,
    *,
    explicit_pwd: str = "",
    context: str = "",
    extract_code: bool = True,
) -> tuple[str, str]:
    cleaned = _clean_share_url(raw_url)
    if not cleaned:
        return "", ""
    code = ""
    if extract_code:
        code = normalize_share_code(explicit_pwd) or extract_share_code(cleaned, context)
    final_url = strip_code_fragment(cleaned)
    return final_url, code


def _clean_dt(dt: str) -> str:
    return normalize_date_text(dt)


def _extract_pwd(url: str, context: str = "") -> str:
    return extract_share_code(url, context)

_NAT64_WELL_KNOWN_PREFIX = ipaddress.ip_network("64:ff9b::/96")


def _is_private_or_loopback_host(url: str) -> bool:
    try:
        raw_host = urlsplit(url).hostname or ""
    except ValueError:
        return True
    host = raw_host.strip().rstrip(".").lower()
    if not host:
        return False
    if (
        host in ("localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback")
        or host.endswith((".localhost", ".local", ".internal", ".lan", ".arpa", ".home.arpa"))
    ):
        return True
    if "%" in host:
        host = host.split("%", 1)[0]
        if not host:
            return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.version == 6 and (
        ip.is_site_local
        or ip.sixtofour is not None
        or ip.teredo is not None
        or ip in _NAT64_WELL_KNOWN_PREFIX
    ):
        return True
    return bool(
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _stopped(stop) -> bool:
    if stop is None:
        return False
    return bool(stop() if callable(stop) else stop.is_set())


_MAX_REDIRECTS = 5
_REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})
_LIVE_CONNECT_TIMEOUT_S = 1.2
_LIVE_ADAPTER_TIMEOUT_S = 2.8
_LIVE_WALL_BUDGET_S = 3.2

_EXT_PAN123_HOST_RE = re.compile(r"(?:^|\.)(?:123pan|123684|123865|123912|123592)\.(?:com|cn)$", re.I)
_EXT_LANZOU_HOST_RE = re.compile(
    r"(?:^|\.)(?:lanzou[a-z]?|lanzn|lanzv|lanpw|ilanzou|woozooo)\.(?:com|cn|net)$",
    re.I,
)
_EXT_ALI_HOST_RE = re.compile(r"(?:^|\.)(?:alipan|aliyundrive)\.com$", re.I)
_EXT_UC_HOST_RE = re.compile(r"(?:^|\.)(?:drive|fast)\.uc\.cn$", re.I)
_EXT_QUARK_HOST_RE = re.compile(r"(?:^|\.)pan\.quark\.cn$", re.I)
_EXT_BAIDU_HOST_RE = re.compile(r"(?:^|\.)(?:pan|yun)\.baidu\.com$", re.I)
_EXT_XUNLEI_HOST_RE = re.compile(r"(?:^|\.)pan\.xunlei\.com$", re.I)
_EXT_139_HOST_RE = re.compile(r"(?:^|\.)(?:(?:caiyun|yun)\.139\.com|feixin\.10086\.cn)$", re.I)
_EXT_189_HOST_RE = re.compile(r"(?:^|\.)cloud\.189\.cn$", re.I)

_SPECIAL_SHARE_RE = re.compile(r"(?:thunder|flashget|qqdl)://[A-Za-z0-9+/=_-]+", re.I)
_BARE_NETDISK_URL_RE = re.compile(
    r"(?<![A-Za-z0-9./:])("
    r"(?:pan\.quark\.cn|(?:www\.)?(?:alipan|aliyundrive)\.com|(?:pan|yun)\.baidu\.com|"
    r"(?:www\.)?(?:123pan|123684|123865|123912|123592)\.(?:com|cn)|"
    r"(?:drive|fast)\.uc\.cn|pan\.xunlei\.com|"
    r"[a-z0-9-]+\.(?:lanzou[a-z]?|lanzn|lanzv|lanpw|ilanzou|woozooo)\.(?:com|cn|net)|"
    r"(?:caiyun|yun)\.139\.com|feixin\.10086\.cn|cloud\.189\.cn)"
    r"/[^\s<>\"'`(\[\u3000\uff0c\u3002\uff1b\uff08\uff09\u3010\u3011]+)",
    re.I,
)
_TAG_LINK_ATTR_RE = re.compile(
    r"<[a-zA-Z0-9]+\b[^>]*?(?:href|data-url|data-href|data-link|data-clipboard-text)\s*=\s*[\"']([^\"']+)[\"'][^>]*>",
    re.I,
)
_TAG_DATA_PWD_RE = re.compile(
    r"(?:data-pwd|data-code|data-pass|data-password|data-extract-code)\s*=\s*[\"']([^\"']+)[\"']",
    re.I,
)
_BLOCK_BREAK_RE = re.compile(
    r"(?:</(?:p|div|li|tr|td|blockquote|section|article|h[1-6])\b|<br\b|[\r\n])",
    re.I,
)
_NEXT_LINK_START_RE = re.compile(
    r"(?:https?://|magnet:\?|(?:thunder|flashget|qqdl)://|<a\b)",
    re.I,
)
_REDIRECT_QUERY_KEYS: frozenset[str] = frozenset({
    "url", "target", "u", "goto", "to", "link", "jump", "redirect", "dest",
})


def _resolve_adapter_platform(raw_type: str, url: str) -> str:
    """Resolve netdisk platform including newly added 123684/123865/123592, alipan, uc, 139, and lanzou mirrors."""
    plat = normalize_platform(raw_type, url)
    if plat:
        return plat
    if url:
        host = (urlsplit(url if "://" in url else "https://" + url).hostname or "").lower()
        if _EXT_PAN123_HOST_RE.search(host):
            return "pan123"
        if _EXT_LANZOU_HOST_RE.search(host):
            return "lanzou"
        if _EXT_ALI_HOST_RE.search(host):
            return "aliyun"
        if _EXT_UC_HOST_RE.search(host):
            return "uc"
        if _EXT_QUARK_HOST_RE.search(host):
            return "quark"
        if _EXT_BAIDU_HOST_RE.search(host):
            return "baidu"
        if _EXT_XUNLEI_HOST_RE.search(host):
            return "xunlei"
        if _EXT_139_HOST_RE.search(host):
            return "cloud139"
        if _EXT_189_HOST_RE.search(host):
            return "cloud189"
    return ""


def _unwrap_article_share_url(raw_u: str) -> str:
    """Unwrap special schemes, share shorteners, and blog /go?url=... (URL-encoded or Base64) jump links."""
    import base64 as _b64
    from .router import decode_special_link, unwrap_share_url

    s = html.unescape(str(raw_u or "")).replace(r"\/", "/").strip()
    if not s:
        return ""
    if s.lower().startswith(("thunder://", "flashget://", "qqdl://")):
        s = decode_special_link(s) or s
    elif not s.lower().startswith(("http://", "https://", "magnet:")):
        if _BARE_NETDISK_URL_RE.match(s):
            s = "https://" + s
    unwrapped = unwrap_share_url(s)
    if _resolve_adapter_platform("", unwrapped):
        return unwrapped
    try:
        sp = urlsplit(unwrapped)
    except ValueError:
        return unwrapped
    if sp.query:
        for k, v in parse_qsl(sp.query, keep_blank_values=False):
            if k.strip().lower() not in _REDIRECT_QUERY_KEYS:
                continue
            cand = unquote(v.strip())
            if cand.lower().startswith(("http://", "https://", "magnet:")):
                inner = unwrap_share_url(cand)
                if _resolve_adapter_platform("", inner):
                    return inner
            if re.fullmatch(r"[A-Za-z0-9+/=_-]{16,}", v.strip()):
                token = v.strip()
                pad = (-len(token)) % 4
                try:
                    raw_b = (
                        _b64.urlsafe_b64decode(token + ("=" * pad))
                        if ("-" in token or "_" in token)
                        else _b64.b64decode(token + ("=" * pad))
                    )
                    dec = raw_b.decode("utf-8", errors="ignore").strip()
                    if dec.lower().startswith(("http://", "https://", "magnet:")):
                        inner = unwrap_share_url(dec)
                        if _resolve_adapter_platform("", inner):
                            return inner
                except (ValueError, TypeError) as exc:
                    _log.debug("netdisk_adapters: redirect base64 decode skipped: %s", exc)
    return unwrapped


def _scoped_context_for_offset(body: str, end_pos: int) -> str:
    """Extract strictly scoped extraction-code prose after a link without bleeding into neighboring links."""
    if end_pos < 0 or end_pos >= len(body):
        return ""
    window = body[end_pos : end_pos + 320]
    brk = _BLOCK_BREAK_RE.search(window)
    same_block = window[: brk.start()] if brk else window
    nxt_lk = _NEXT_LINK_START_RE.search(same_block)
    if nxt_lk:
        same_block = same_block[: nxt_lk.start()]
    nxt_bare = _BARE_NETDISK_URL_RE.search(same_block)
    if nxt_bare:
        same_block = same_block[: nxt_bare.start()]
    ctx = html.unescape(_HTML_TAG_RE.sub(" ", same_block)).strip()
    if extract_share_code("", ctx) or _NO_CODE_HINT_RE.search(ctx) or not brk:
        return ctx
    # Peek one immediately adjacent URL-free line only when it explicitly carries an extraction-code label.
    after = window[brk.end() :]
    after_stripped = re.sub(r"^(?:\s*<(?:p|div|li|span|strong|b)\b[^>]*>\s*)+", "", after, flags=re.I)
    brk2 = _BLOCK_BREAK_RE.search(after_stripped)
    next_line_raw = after_stripped[: brk2.start()] if brk2 else after_stripped[:96]
    if (
        next_line_raw
        and not _NEXT_LINK_START_RE.search(next_line_raw)
        and not _BARE_NETDISK_URL_RE.search(next_line_raw)
    ):
        next_plain = html.unescape(_HTML_TAG_RE.sub(" ", next_line_raw)).strip()
        if len(next_plain) <= 64 and extract_share_code("", next_plain):
            return f"{ctx} {next_plain}".strip()
    return ctx


def _extract_article_netdisk_hits(
    raw_blob: str,
    *,
    title: str,
    date_text: str,
    source: NetdiskSource,
    channel: str,
    target_platforms: set[str] | None = None,
) -> list[NetdiskHit]:
    """Deeply extract multi-netdisk share links and strictly scoped codes from WP/RSS/Discourse/HTML articles."""
    if not raw_blob:
        return []
    body = raw_blob.replace(r"\/", "/")
    plain = html.unescape(_HTML_TAG_RE.sub(" ", body))
    candidates: list[tuple[str, str, int, bool]] = []  # (raw_url, explicit_pwd, end_pos_in_source, in_body)

    for m in _TAG_LINK_ATTR_RE.finditer(body):
        tag_txt = m.group(0)
        raw_u = m.group(1)
        m_pwd = _TAG_DATA_PWD_RE.search(tag_txt)
        exp_pwd = m_pwd.group(1).strip() if m_pwd else ""
        candidates.append((raw_u, exp_pwd, m.end(), True))

    for pat in (_URL_RE, _MAGNET_RE, _SPECIAL_SHARE_RE):
        for m in pat.finditer(plain):
            candidates.append((m.group(0), "", m.end(), False))

    for m in _BARE_NETDISK_URL_RE.finditer(plain):
        candidates.append(("https://" + m.group(1), "", m.end(), False))

    hits_by_url: dict[str, NetdiskHit] = {}
    url_order: list[str] = []
    for raw_u, exp_pwd, end_pos, in_body in candidates:
        unwrapped = _unwrap_article_share_url(raw_u)
        cleaned_raw = _clean_share_url(unwrapped)
        if not cleaned_raw:
            continue
        plat = _resolve_adapter_platform("", cleaned_raw)
        if not plat or (target_platforms and plat not in target_platforms):
            continue
        if in_body:
            ctx = _scoped_context_for_offset(body, end_pos)
        else:
            raw_needle = raw_u[8:] if raw_u.startswith("https://") and raw_u not in body else raw_u
            bpos = body.find(raw_needle)
            if bpos >= 0:
                ctx = _scoped_context_for_offset(body, bpos + len(raw_needle))
            else:
                ctx = _scoped_context_for_offset(plain, end_pos)
        url, pwd = _clean_url_and_code(
            cleaned_raw,
            explicit_pwd=exp_pwd,
            context=ctx,
            extract_code=(plat in ALL_NETDISK_FILTER_PLATFORMS),
        )
        if not url:
            continue
        sz_txt = _extract_size_hint(ctx, title, plain[:2400])
        if url in hits_by_url:
            prev = hits_by_url[url]
            if (pwd and not prev.password) or (sz_txt and not prev.size_text):
                hits_by_url[url] = NetdiskHit(
                    platform=prev.platform,
                    title=prev.title,
                    url=prev.url,
                    password=prev.password or pwd,
                    size_text=prev.size_text or sz_txt,
                    date_text=prev.date_text,
                    source_id=prev.source_id,
                    source_name=prev.source_name,
                    channel=prev.channel,
                    sources=prev.sources,
                )
            continue
        url_order.append(url)
        hits_by_url[url] = NetdiskHit(
            platform=plat,
            title=title or url,
            url=url,
            password=pwd,
            size_text=sz_txt,
            date_text=date_text,
            source_id=source.id,
            source_name=source.name,
            channel=channel,
            sources=(source.name,),
        )
    return [hits_by_url[u] for u in url_order]


def _redirect_method(status: int, method: str) -> str:
    """The method a followed redirect keeps (same rule as requests/browsers)."""
    if status == 303 and method != "HEAD":
        return "GET"
    if status in (301, 302) and method == "POST":
        return "GET"
    return method


def _read_bounded_body(resp) -> bytes:
    chunks: list[bytes] = []
    total = 0
    for chunk in resp.iter_content(chunk_size=16384):
        if not chunk:
            continue
        total += len(chunk)
        if total > _MAX_BODY_BYTES:
            chunks.append(chunk[: max(0, _MAX_BODY_BYTES - (total - len(chunk)))])
            break
        chunks.append(chunk)
    return b"".join(chunks)


def _http_fetch(
    url: str,
    *,
    method: str = "GET",
    json_body: dict | None = None,
    headers: dict[str, str] | None = None,
    proxy: str | None = None,
    timeout: float = 15.0,
    allow_private: bool = False,
) -> tuple[int, str, str]:
    """Bounded HTTP helper returning (status_code, text, final_url).

    Redirects are followed manually so that every hop is checked against _is_private_or_loopback_host: a public
    search endpoint that answers 302 Location: http://127.0.0.1/ must not become an SSRF bridge. allow_private=True
    keeps its meaning for deliberately self-hosted (LAN/loopback) sources - the private initial endpoint stays
    reachable and its redirects may stay private - but a public initial endpoint may never redirect into a
    private/loopback address.
    """
    origin_private = _is_private_or_loopback_host(url)
    if origin_private and not allow_private:
        raise ValueError("非自建源禁止访问本机或内网地址")
    private_hops_ok = bool(allow_private and origin_private)
    req_headers = {"User-Agent": _DEFAULT_UA, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"}
    if headers:
        req_headers.update(headers)
    cur_url = str(url)
    cur_method = method.upper()
    cur_json = json_body
    with requests.Session() as sess:
        # Local/LAN self-hosted services (e.g. PanSou on 127.0.0.1) must bypass system/Clash proxy
        if origin_private:
            sess.trust_env = False
        for hop in range(_MAX_REDIRECTS + 1):
            hop_private = _is_private_or_loopback_host(cur_url)
            if hop_private and not private_hops_ok:
                raise ValueError("非自建源禁止访问本机或内网地址（含重定向跳转）")
            proxies = {"http": None, "https": None} if hop_private else ({"http": proxy, "https": proxy} if proxy else None)
            read_to = max(0.2, float(timeout))
            conn_to = min(_LIVE_CONNECT_TIMEOUT_S, read_to) if read_to <= 3.5 else min(4.0, read_to)
            resp = sess.request(
                method=cur_method,
                url=cur_url,
                json=cur_json,
                headers=req_headers,
                proxies=proxies,
                timeout=(conn_to, read_to),
                stream=True,
                allow_redirects=False,
            )
            final_url = str(resp.url or cur_url)
            status = int(resp.status_code)
            location = resp.headers.get("Location") or resp.headers.get("location")
            if status not in _REDIRECT_CODES or not location:
                raw = _read_bounded_body(resp)
                text = decode_html_bytes(raw, resp.headers.get("Content-Type", ""), resp.encoding)
                try:
                    resp.close()
                except (OSError, RuntimeError) as exc:
                    _log.debug("netdisk_adapters: response close error: %s", exc)
                return status, text, final_url
            try:
                resp.close()
            except (OSError, RuntimeError) as exc:
                _log.debug("netdisk_adapters: redirect response close error: %s", exc)
            if hop >= _MAX_REDIRECTS:
                raise ValueError(f"重定向次数超过上限（{_MAX_REDIRECTS} 次），已中止")
            next_url = urljoin(final_url, str(location).strip())
            next_parts = urlsplit(next_url)
            if next_parts.scheme not in ("http", "https") or not next_parts.hostname:
                raise ValueError("重定向目标不是有效的 HTTP(S) 地址，已中止")
            if _is_private_or_loopback_host(next_url) and not private_hops_ok:
                raise ValueError("非自建源禁止通过重定向访问本机或内网地址")
            if next_parts.hostname != urlsplit(cur_url).hostname:
                req_headers.pop("Authorization", None)  # never leak a source token to the redirect host
            next_method = _redirect_method(status, cur_method)
            if next_method != cur_method:
                cur_json = None
                req_headers.pop("Content-Type", None)
            cur_method = next_method
            cur_url = next_url
    raise ValueError("重定向处理异常，已中止")  # pragma: no cover - the loop always returns or raises


# ---------------------------------------------------------------------------
# 1. PanSou / PanSeek API adapter
# ---------------------------------------------------------------------------
def parse_pansou_response(
    payload: dict,
    source: NetdiskSource,
    *,
    target_platforms: set[str] | None = None,
) -> list[NetdiskHit]:
    """Parse fish2018/pansou or huanyu-a/panseek /api/search JSON response."""
    if not isinstance(payload, dict):
        return []
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    hits: list[NetdiskHit] = []

    def _consume_item(raw_type: str, item: dict) -> None:
        if not isinstance(item, dict):
            return
        from .router import unwrap_share_url
        raw_u = unwrap_share_url(str(item.get("url") or item.get("link") or ""))
        cleaned_raw = _clean_share_url(raw_u)
        if not cleaned_raw:
            return
        plat = _resolve_adapter_platform(raw_type, cleaned_raw)
        if not plat:
            return
        if target_platforms and plat not in target_platforms:
            return
        raw_pwd = str(
            item.get("password")
            or item.get("pwd")
            or item.get("code")
            or item.get("extract_code")
            or item.get("passcode")
            or ""
        ).strip()
        note = str(item.get("note") or item.get("title") or item.get("name") or "").strip()
        url, pwd = _clean_url_and_code(
            cleaned_raw,
            explicit_pwd=raw_pwd,
            context=note,
            extract_code=(plat in ALL_NETDISK_FILTER_PLATFORMS),
        )
        if not url:
            return
        dt = _clean_dt(str(item.get("datetime") or item.get("date") or item.get("time") or ""))
        origin_src = str(item.get("source") or "").strip()
        raw_sz = item.get("size_bytes") if item.get("size_bytes") is not None else item.get("size")
        sb = parse_size_bytes(raw_sz) if raw_sz is not None else None
        sz_txt = ""
        if sb is not None:
            sz_txt = format_size_compact(sb)
        else:
            cand_sz = str(item.get("size") or "").strip()
            sz_txt = cand_sz if cand_sz and parse_size_bytes(cand_sz) is not None else _extract_size_hint(note)
        hits.append(
            NetdiskHit(
                platform=plat,
                title=note or url,
                url=url,
                password=pwd,
                size_text=sz_txt,
                size_bytes=sb,
                date_text=dt,
                source_id=source.id,
                source_name=source.name,
                channel=origin_src,
                sources=(source.name,),
            )
        )

    merged = data.get("merged_by_type")
    if isinstance(merged, dict):
        for cloud_type, entries in merged.items():
            if isinstance(entries, list):
                for entry in entries:
                    _consume_item(str(cloud_type), entry)

    results = data.get("results")
    if isinstance(results, list):
        for row in results:
            if not isinstance(row, dict):
                continue
            row_title = str(row.get("title") or row.get("content") or "").strip()
            row_dt = str(row.get("datetime") or "").strip()
            row_ch = str(row.get("channel") or "").strip()
            links = row.get("links")
            if isinstance(links, list):
                for lk in links:
                    if isinstance(lk, dict):
                        enriched = dict(lk)
                        enriched.setdefault("note", row_title)
                        enriched.setdefault("datetime", row_dt)
                        enriched.setdefault("source", row_ch)
                        _consume_item(str(lk.get("type") or ""), enriched)
            else:
                _consume_item(str(row.get("type") or ""), row)

    items = data.get("items")
    if isinstance(items, list):
        for entry in items:
            if isinstance(entry, dict):
                _consume_item(str(entry.get("type") or entry.get("platform") or ""), entry)

    return hits


_PANSOU_BACKUP_ENDPOINTS: dict[str, tuple[str, ...]] = {
    "pansou_public": (
        "https://so.252035.xyz/api/search",
        "https://pansou.top/api/search",
    ),
}

_PUBLIC_WP_BACKUP_ENDPOINTS: tuple[str, ...] = (
    "https://www.luochenzhimu.com/wp-json/wp/v2/posts",
    "https://www.flysheep6.com/wp-json/wp/v2/posts",
    "https://www.ittel.cn/wp-json/wp/v2/posts",
    "https://www.freedidi.com/wp-json/wp/v2/posts",
)

_DEAD_PANSEARCH_HOSTS: frozenset[str] = frozenset({
    "www.pansearch.me",
    "pansearch.me",
    "www.pansearch.cc",
    "pansearch.cc",
})


def _allow_live_backup(fetcher: Callable | None) -> bool:
    return fetcher is None and not bool(os.environ.get("PYTEST_CURRENT_TEST"))


def _search_public_wp_backups(
    source: NetdiskSource,
    keyword: str,
    target_platforms: set[str],
    *,
    proxy: str | None = None,
    timeout: float = 6.5,
    fetcher: Callable | None = None,
    endpoints: tuple[str, ...] = _PUBLIC_WP_BACKUP_ENDPOINTS,
) -> list[NetdiskHit]:
    """Query verified domestic WordPress REST software/resource mirrors when primary index is unreachable."""
    fn = fetcher or _http_fetch
    ep_list = tuple(endpoints or ())
    if not ep_list:
        return []
    q = quote(keyword, safe="")

    # Live network: race multiple domestic mirrors in parallel under a tight non-blocking deadline.
    if fetcher is None and len(ep_list) > 1:
        budget = max(0.25, min(float(timeout), _LIVE_ADAPTER_TIMEOUT_S))
        deadline = time.monotonic() + budget

        def _probe_wp(base: str) -> list[NetdiskHit]:
            rem = deadline - time.monotonic()
            if rem <= 0.15:
                return []
            sep = "&" if "?" in base else "?"
            url = f"{base}{sep}search={q}&per_page=10&_fields=id,date,title,content,link"
            status, text, _ = fn(
                url,
                method="GET",
                headers={"Accept": "application/json"},
                proxy=proxy if source.needs_proxy else None,
                timeout=min(_LIVE_ADAPTER_TIMEOUT_S, rem),
                allow_private=False,
            )
            if status >= 400:
                raise RuntimeError(f"HTTP {status}")
            return parse_wp_json_response(json.loads(text), source, target_platforms=target_platforms)

        collected: list[NetdiskHit] = []
        last_exc: Exception | None = None
        pool = ThreadPoolExecutor(max_workers=min(3, len(ep_list)))
        try:
            futs = [pool.submit(_probe_wp, base) for base in ep_list]
            try:
                for fut in as_completed(futs, timeout=budget):
                    try:
                        hits = fut.result()
                    except Exception as exc:
                        last_exc = exc
                        continue
                    if hits:
                        collected.extend(hits)
                        break
            except TimeoutError:
                pass
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        if collected:
            return list(merge_netdisk_hits(collected))
        if last_exc is not None:
            raise last_exc
        return []

    deadline = time.monotonic() + max(0.3, min(float(timeout), 8.0))
    collected = []
    last_exc = None
    for base in ep_list:
        remaining = deadline - time.monotonic()
        if remaining <= 0.15:
            break
        sep = "&" if "?" in base else "?"
        url = f"{base}{sep}search={q}&per_page=10&_fields=id,date,title,content,link"
        try:
            status, text, _ = fn(
                url,
                method="GET",
                headers={"Accept": "application/json"},
                proxy=proxy if source.needs_proxy else None,
                timeout=min(4.5, remaining),
                allow_private=False,
            )
            if status >= 400:
                raise RuntimeError(f"HTTP {status}")
            hits = parse_wp_json_response(json.loads(text), source, target_platforms=target_platforms)
            if hits:
                collected.extend(hits)
                break
        except Exception as exc:
            last_exc = exc
            continue
    if collected:
        return list(merge_netdisk_hits(collected))
    if last_exc is not None:
        raise last_exc
    return []


def build_pansou_search_url(
    endpoint: str,
    keyword: str,
    *,
    target_platforms: set[str] | None = None,
    channels: Iterable[str] = (),
) -> str:
    """Build a well-formed PanSou / PanSeek GET search URL with encoded query parameters (avoiding bare 400 errors)."""
    ep = (endpoint or "").strip()
    if not ep:
        raise ValueError("PanSou 源未配置接口地址")
    kw_val = (keyword or "").strip() or "potplayer"
    if "{keyword}" in ep or "{query}" in ep:
        q_enc = quote(kw_val, safe="")
        built = ep.replace("{keyword}", q_enc).replace("{query}", q_enc)
        sp = urlsplit(built)
        existing_keys = {k.lower() for k, _ in parse_qsl(sp.query, keep_blank_values=True)}
        extra: list[tuple[str, str]] = []
        if "res" not in existing_keys:
            extra.append(("res", "merge"))
        if target_platforms and not set(ALL_NETDISK_FILTER_PLATFORMS).issubset(target_platforms) and "cloud_types" not in existing_keys:
            cts = sorted({PLATFORM_TO_PANSOU_TYPE[p] for p in target_platforms if p in PLATFORM_TO_PANSOU_TYPE})
            if cts:
                extra.append(("cloud_types", ",".join(cts)))
        if extra:
            sep = "&" if sp.query else "?"
            return f"{built}{sep}{urlencode(extra)}"
        return built

    sp = urlsplit(ep)
    kept = [
        (k, v)
        for k, v in parse_qsl(sp.query, keep_blank_values=False)
        if k.lower() not in {"kw", "keyword", "q", "res", "cloud_types", "channels"}
    ]
    kept.append(("kw", kw_val))
    kept.append(("res", "merge"))
    if target_platforms and not set(ALL_NETDISK_FILTER_PLATFORMS).issubset(target_platforms):
        cts = sorted({PLATFORM_TO_PANSOU_TYPE[p] for p in target_platforms if p in PLATFORM_TO_PANSOU_TYPE})
        if cts:
            kept.append(("cloud_types", ",".join(cts)))
    ch_list = [str(c).strip() for c in (channels or ()) if str(c).strip()]
    if ch_list:
        kept.append(("channels", ",".join(ch_list)))
    return urlunsplit((sp.scheme, sp.netloc, sp.path, urlencode(kept), ""))


def _search_pansou(
    source: NetdiskSource,
    keyword: str,
    target_platforms: set[str],
    *,
    proxy: str | None,
    timeout: float,
    fetcher: Callable | None,
) -> list[NetdiskHit]:
    raw_ep = source.endpoint.strip()
    if not raw_ep:
        raise ValueError("PanSou 源未配置接口地址")
    kw_val = (keyword or "").strip() or "potplayer"
    # Filter dead legacy pansou.252035.xyz mirror automatically unless explicitly mocked
    endpoints = [
        u.strip()
        for u in re.split(r"[\s,;，；\r\n]+", raw_ep)
        if u.strip() and (fetcher is not None or "pansou.252035.xyz" not in u.lower())
    ]
    if not endpoints:
        endpoints = [raw_ep]
    if len(endpoints) == 1 and source.id in _PANSOU_BACKUP_ENDPOINTS and fetcher is None:
        for alt in _PANSOU_BACKUP_ENDPOINTS[source.id]:
            if alt not in endpoints:
                endpoints.append(alt)

    body: dict = {"kw": kw_val, "res": "merge"}
    if target_platforms and not set(ALL_NETDISK_FILTER_PLATFORMS).issubset(target_platforms):
        cloud_types = sorted({PLATFORM_TO_PANSOU_TYPE[p] for p in target_platforms if p in PLATFORM_TO_PANSOU_TYPE})
        if cloud_types:
            body["cloud_types"] = cloud_types
    if source.channels:
        body["channels"] = list(source.channels)
    base_headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if source.token:
        base_headers["Authorization"] = f"Bearer {source.token}"
    fn = fetcher or _http_fetch
    adapter_budget = max(0.25, min(float(timeout), _LIVE_ADAPTER_TIMEOUT_S)) if fetcher is None else float(timeout)
    deadline = time.monotonic() + max(0.25, adapter_budget)
    last_exc: Exception | None = None

    def _build_ep_headers(ep: str, *, for_get: bool = False) -> dict[str, str]:
        req_h = dict(base_headers)
        if for_get:
            req_h.pop("Content-Type", None)
        if not _is_private_or_loopback_host(ep):
            ep_parts = urlsplit(ep)
            if ep_parts.scheme in ("http", "https") and ep_parts.netloc:
                origin = f"{ep_parts.scheme}://{ep_parts.netloc}"
                req_h.setdefault("Origin", origin)
                req_h.setdefault("Referer", origin + "/")
        return req_h

    def _call_pansou_once(ep: str, hop_to: float) -> tuple[int, str]:
        q_keys = {k.lower() for k, _ in parse_qsl(urlsplit(ep).query, keep_blank_values=True)}
        prefer_get = "{keyword}" in ep or "{query}" in ep or bool(q_keys & {"kw", "keyword", "q"})
        if prefer_get:
            get_url = build_pansou_search_url(
                ep, kw_val, target_platforms=target_platforms, channels=source.channels
            )
            st, txt, _ = fn(
                get_url,
                method="GET",
                headers=_build_ep_headers(ep, for_get=True),
                proxy=proxy if source.needs_proxy else None,
                timeout=hop_to,
                allow_private=True,
            )
            return st, txt
        st, txt, _ = fn(
            ep,
            method="POST",
            json_body=body,
            headers=_build_ep_headers(ep, for_get=False),
            proxy=proxy if source.needs_proxy else None,
            timeout=hop_to,
            allow_private=True,
        )
        need_get_fallback = st in (400, 405, 415, 422)
        if not need_get_fallback and st == 200:
            try:
                probe_obj = json.loads(txt)
                if isinstance(probe_obj, dict) and probe_obj.get("code") == 400:
                    need_get_fallback = True
            except (ValueError, TypeError) as exc:
                _log.debug("netdisk_adapters: pansou response not JSON during probe: %s", exc)
        if need_get_fallback:
            get_url = build_pansou_search_url(
                ep, kw_val, target_platforms=target_platforms, channels=source.channels
            )
            rem_get = max(0.25, deadline - time.monotonic()) if fetcher is None else hop_to
            st, txt, _ = fn(
                get_url,
                method="GET",
                headers=_build_ep_headers(ep, for_get=True),
                proxy=proxy if source.needs_proxy else None,
                timeout=min(hop_to, rem_get),
                allow_private=True,
            )
        return st, txt

    if fetcher is None and len(endpoints) > 1:
        race_budget = min(adapter_budget, 2.4)

        def _query_ep(ep: str) -> list[NetdiskHit]:
            rem = deadline - time.monotonic()
            if rem <= 0.15:
                return []
            status, text = _call_pansou_once(ep, min(race_budget, rem))
            if status >= 400:
                raise RuntimeError(f"HTTP {status}")
            payload = json.loads(text)
            if isinstance(payload, dict) and payload.get("code") not in (None, 0, 200):
                raise RuntimeError(str(payload.get("message") or f"API code={payload.get('code')}"))
            return parse_pansou_response(payload, source, target_platforms=target_platforms)

        pool = ThreadPoolExecutor(max_workers=min(4, len(endpoints)))
        try:
            futs = [pool.submit(_query_ep, ep) for ep in endpoints]
            try:
                for fut in as_completed(futs, timeout=race_budget):
                    try:
                        parsed = fut.result()
                    except Exception as exc:
                        last_exc = exc
                        continue
                    if parsed:
                        return parsed
            except TimeoutError:
                pass
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
    else:
        for endpoint in endpoints:
            remaining = deadline - time.monotonic()
            if fetcher is None and remaining <= 0.2:
                break
            allow_retry = fetcher is None and not _is_private_or_loopback_host(endpoint) and len(endpoints) == 1
            for attempt in range(2 if allow_retry else 1):
                rem_now = deadline - time.monotonic()
                if fetcher is None and rem_now <= 0.15:
                    break
                hop_timeout = (
                    min(adapter_budget, _LIVE_ADAPTER_TIMEOUT_S, max(0.2, rem_now))
                    if fetcher is None
                    else adapter_budget
                )
                try:
                    status, text = _call_pansou_once(endpoint, hop_timeout)
                    if status in (502, 503, 504) and allow_retry and attempt == 0 and (deadline - time.monotonic()) > 0.6:
                        time.sleep(0.15)
                        continue
                    if status >= 400:
                        raise RuntimeError(f"HTTP {status}")
                    payload = json.loads(text)
                    if isinstance(payload, dict) and payload.get("code") not in (None, 0, 200):
                        raise RuntimeError(str(payload.get("message") or f"API code={payload.get('code')}"))
                    parsed = parse_pansou_response(payload, source, target_platforms=target_platforms)
                    if parsed or len(endpoints) == 1 or endpoint == endpoints[-1]:
                        return parsed
                except Exception as exc:
                    last_exc = exc
                    if allow_retry and attempt == 0 and (deadline - time.monotonic()) > 0.6:
                        time.sleep(0.15)
                        continue
                    break
    if source.id == "pansou_public" and _allow_live_backup(fetcher):
        rem = deadline - time.monotonic()
        if rem > 0.35:
            try:
                return _search_public_wp_backups(
                    source, kw_val, target_platforms, proxy=proxy, timeout=min(_LIVE_ADAPTER_TIMEOUT_S, rem)
                )
            except Exception as exc:
                _log.debug("netdisk_adapters: pansou public WP backup fallback failed: %s", exc)
    if last_exc is not None:
        raise last_exc
    return []


# ---------------------------------------------------------------------------
# 1b. PanSearch Web (__NEXT_DATA__) direct domestic adapter
# ---------------------------------------------------------------------------
def parse_pansearch_html(
    html_text: str,
    source: NetdiskSource,
    *,
    target_platforms: set[str] | None = None,
) -> list[NetdiskHit]:
    """Parse Next.js __NEXT_DATA__ JSON embedded in pansearch.me search HTML."""
    m = _NEXT_DATA_RE.search(html_text or "")
    if not m:
        return []
    try:
        nd = json.loads(m.group(1))
    except Exception:
        return []
    data = ((nd.get("props") or {}).get("pageProps") or {}).get("data") or {}
    items = data.get("data")
    if not isinstance(items, list):
        return []
    hits: list[NetdiskHit] = []
    for row in items:
        if not isinstance(row, dict):
            continue
        raw_content = str(row.get("content") or "")
        if not raw_content:
            continue
        plain = html.unescape(_HTML_TAG_RE.sub("", raw_content))
        title = _extract_title_from_post(plain, "")
        size_m = re.search(r"大小\s*[:：]\s*([^\n\r]+)", plain)
        size_text = ""
        if size_m:
            cand = size_m.group(1).strip()
            if cand.lower() not in ("n", "ng", "null", "none", "-", "未知"):
                size_text = cand[:48]
        dt = _clean_dt(str(row.get("time") or ""))
        raw_pan = str(row.get("pan") or "").strip().lower()
        seen_in_row: set[str] = set()
        lines = plain.splitlines()
        for idx, line in enumerate(lines):
            line_urls = _URL_RE.findall(line) + _MAGNET_RE.findall(line)
            if not line_urls:
                continue
            next_line = lines[idx + 1].strip() if idx + 1 < len(lines) else ""
            scope_text = line + ("\n" + next_line if (next_line and not _URL_RE.search(next_line)) else "")
            line_label = _URL_RE.sub("", line)
            line_label = re.sub(r"^(?:\d+[、.)\s]+)?(?:链接|地址|网盘|夸克|百度|阿里|迅雷|UC|123)?\s*[:：]?\s*", "", line_label).strip(" :：-—")
            for raw_u in line_urls:
                from .router import unwrap_share_url
                cleaned_raw = _clean_share_url(unwrap_share_url(html.unescape(raw_u)))
                if not cleaned_raw:
                    continue
                plat = _resolve_adapter_platform("", cleaned_raw) or _resolve_adapter_platform(raw_pan, cleaned_raw)
                if not plat or (target_platforms and plat not in target_platforms):
                    continue
                url, pwd = _clean_url_and_code(
                    cleaned_raw,
                    context=scope_text,
                    extract_code=(plat in ALL_NETDISK_FILTER_PLATFORMS),
                )
                if not url or url in seen_in_row:
                    continue
                seen_in_row.add(url)
                hit_title = line_label if (len(line_label) >= 4 and len(lines) > 3) else (title or line_label or url)
                row_size = size_text or _extract_size_hint(scope_text, plain)
                hits.append(
                    NetdiskHit(
                        platform=plat,
                        title=hit_title[:200],
                        url=url,
                        password=pwd,
                        size_text=row_size,
                        date_text=dt,
                        source_id=source.id,
                        source_name=source.name,
                        channel=f"pansearch:{raw_pan}" if raw_pan else "pansearch",
                        sources=(source.name,),
                    )
                )
        for raw_u in _HREF_RE.findall(raw_content):
            from .router import unwrap_share_url
            cleaned_raw = _clean_share_url(unwrap_share_url(html.unescape(raw_u)))
            if not cleaned_raw:
                continue
            plat = normalize_platform("", cleaned_raw) or normalize_platform(raw_pan, cleaned_raw)
            if not plat or (target_platforms and plat not in target_platforms):
                continue
            url, pwd = _clean_url_and_code(
                cleaned_raw,
                context=plain if len(seen_in_row) == 0 else "",
                extract_code=(plat in ALL_NETDISK_FILTER_PLATFORMS),
            )
            if not url or url in seen_in_row:
                continue
            seen_in_row.add(url)
            hits.append(
                NetdiskHit(
                    platform=plat,
                    title=title or url,
                    url=url,
                    password=pwd,
                    size_text=size_text,
                    date_text=dt,
                    source_id=source.id,
                    source_name=source.name,
                    channel=f"pansearch:{raw_pan}" if raw_pan else "pansearch",
                    sources=(source.name,),
                )
            )
    return hits


def _search_pansearch_web(
    source: NetdiskSource,
    keyword: str,
    target_platforms: set[str],
    *,
    proxy: str | None,
    timeout: float,
    fetcher: Callable | None,
) -> list[NetdiskHit]:
    base = (source.endpoint or "https://www.pansearch.me/search").strip()
    host = (urlsplit(base).hostname or "").lower()
    # Skip dead legacy pansearch.me DNS lookup on live network and go straight to verified domestic backups
    if host in _DEAD_PANSEARCH_HOSTS and _allow_live_backup(fetcher):
        return _search_public_wp_backups(
            source, keyword, target_platforms, proxy=proxy, timeout=min(float(timeout), _LIVE_ADAPTER_TIMEOUT_S)
        )
    sep = "&" if "?" in base else "?"
    url = f"{base}{sep}keyword={quote(keyword, safe='')}"
    if len(target_platforms) == 1:
        only_plat = next(iter(target_platforms))
        pan_arg = PLATFORM_TO_PANSEARCH_TYPE.get(only_plat)
        if not pan_arg:
            return []
        url += f"&pan={quote(pan_arg, safe='')}"
    fn = fetcher or _http_fetch
    req_timeout = min(float(timeout), _LIVE_ADAPTER_TIMEOUT_S) if fetcher is None else min(float(timeout), 12.0)
    try:
        status, text, _ = fn(
            url,
            method="GET",
            headers={"Accept": "text/html,application/xhtml+xml"},
            proxy=proxy if source.needs_proxy else None,
            timeout=req_timeout,
            allow_private=False,
        )
        if status >= 400:
            raise RuntimeError(f"HTTP {status}")
        return parse_pansearch_html(text, source, target_platforms=target_platforms)
    except Exception:
        if source.id == "pansearch_me" and _allow_live_backup(fetcher):
            return _search_public_wp_backups(
                source, keyword, target_platforms, proxy=proxy, timeout=min(float(timeout), _LIVE_ADAPTER_TIMEOUT_S)
            )
        raise


# ---------------------------------------------------------------------------
# 1c. Domestic WordPress REST API (wp-json/wp/v2/posts) software/netdisk adapter
# ---------------------------------------------------------------------------
def parse_wp_json_response(
    payload: list | dict,
    source: NetdiskSource,
    *,
    target_platforms: set[str] | None = None,
) -> list[NetdiskHit]:
    """Extract netdisk download links (Quark, Alipan, Baidu, 123, UC, Xunlei, Lanzou, CtFile, 139) from WP REST JSON."""
    if not isinstance(payload, list):
        return []
    hits: list[NetdiskHit] = []
    for post in payload:
        if not isinstance(post, dict):
            continue
        raw_title = post.get("title")
        title_html = raw_title.get("rendered", "") if isinstance(raw_title, dict) else str(raw_title or "")
        title = html.unescape(_HTML_TAG_RE.sub("", title_html)).strip()
        raw_content = post.get("content")
        body_html = raw_content.get("rendered", "") if isinstance(raw_content, dict) else str(raw_content or "")
        raw_excerpt = post.get("excerpt")
        exc_html = raw_excerpt.get("rendered", "") if isinstance(raw_excerpt, dict) else str(raw_excerpt or "")
        combined_html = f"{body_html}\n{exc_html}".strip()
        if not combined_html:
            continue
        dt = _clean_dt(str(post.get("date") or post.get("modified") or ""))
        hits.extend(
            _extract_article_netdisk_hits(
                combined_html,
                title=title,
                date_text=dt,
                source=source,
                channel=source.id,
                target_platforms=target_platforms,
            )
        )
    return hits


def _search_wp_json(
    source: NetdiskSource,
    keyword: str,
    target_platforms: set[str],
    *,
    proxy: str | None,
    timeout: float,
    fetcher: Callable | None,
) -> list[NetdiskHit]:
    base = source.endpoint.strip()
    if not base:
        raise ValueError("WordPress 源未配置接口地址")
    sep = "&" if "?" in base else "?"
    url = f"{base}{sep}search={quote(keyword, safe='')}&per_page=10&_fields=id,date,title,content,link"
    headers = {"Accept": "application/json"}
    if source.token:
        headers["Authorization"] = f"Bearer {source.token}"
    fn = fetcher or _http_fetch
    status, text, _ = fn(
        url,
        method="GET",
        headers=headers,
        proxy=proxy if source.needs_proxy else None,
        timeout=min(timeout, 12.0),
        allow_private=True,
    )
    if status >= 400:
        raise RuntimeError(f"HTTP {status}")
    return parse_wp_json_response(json.loads(text), source, target_platforms=target_platforms)


# ---------------------------------------------------------------------------
# 1d. Generic 2-step domestic HTML search -> detail page netdisk extractor
# ---------------------------------------------------------------------------
_TITLE_TAG_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_H1_TAG_RE = re.compile(r"<h1[^>]*>(.*?)</h1>", re.I | re.S)
_DETAIL_HREF_RE = re.compile(r'href=["\']([^"\']+\.html?)["\']', re.I)


def parse_detail_page_html(
    html_text: str,
    source: NetdiskSource,
    *,
    page_url: str = "",
    target_platforms: set[str] | None = None,
) -> list[NetdiskHit]:
    """Extract netdisk download links + scoped passwords from a domestic article/detail HTML page."""
    if not html_text:
        return []
    m_h1 = _H1_TAG_RE.search(html_text)
    m_t = _TITLE_TAG_RE.search(html_text)
    raw_title = (m_h1.group(1) if m_h1 else "") or (m_t.group(1) if m_t else "")
    title = html.unescape(_HTML_TAG_RE.sub(" ", raw_title))
    title = re.sub(r"\s+", " ", title).strip()
    title = re.split(r"\s+[-|_–—]\s+", title, maxsplit=1)[0].strip()
    page_dt = _extract_html_date(html_text)
    return _extract_article_netdisk_hits(
        html_text,
        title=title or page_url,
        date_text=page_dt,
        source=source,
        channel=source.id,
        target_platforms=target_platforms,
    )


def _extract_same_origin_detail_urls(search_html: str, base_url: str, *, limit: int = 3) -> list[str]:
    base_host = (urlsplit(base_url).hostname or "").lower()
    if not base_host:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for raw in _DETAIL_HREF_RE.findall(search_html or ""):
        low = raw.lower()
        if any(skip in low for skip in ("search.html", "index.html", "login", "register", "about", "privacy", "sitemap", "tag/")):
            continue
        full = urljoin(base_url, html.unescape(raw)).split("#", 1)[0]
        sp = urlsplit(full)
        if sp.scheme not in ("http", "https") or (sp.hostname or "").lower() != base_host:
            continue
        if full == base_url or full in seen:
            continue
        seen.add(full)
        out.append(full)
        if len(out) >= limit:
            break
    return out


def _search_html_detail_web(
    source: NetdiskSource,
    keyword: str,
    target_platforms: set[str],
    *,
    proxy: str | None,
    timeout: float,
    stop,
    fetcher: Callable | None,
) -> list[NetdiskHit]:
    tmpl = source.endpoint.strip()
    if not tmpl:
        raise ValueError("网页直连源未配置搜索地址")
    q = quote(keyword, safe="")
    search_url = tmpl.replace("{keyword}", q) if "{keyword}" in tmpl else f"{tmpl}{'&' if '?' in tmpl else '?'}s={q}"
    fn = fetcher or _http_fetch
    total_budget = min(float(timeout), _LIVE_ADAPTER_TIMEOUT_S if fetcher is None else 9.5)
    deadline = time.monotonic() + max(0.2, total_budget)
    req_timeout = min(total_budget, _LIVE_ADAPTER_TIMEOUT_S if fetcher is None else 6.0)
    status, text, final_url = fn(
        search_url,
        method="GET",
        headers={"Accept": "text/html,application/xhtml+xml"},
        proxy=proxy if source.needs_proxy else None,
        timeout=req_timeout,
        allow_private=False,
    )
    if status >= 400:
        raise RuntimeError(f"HTTP {status}")
    # First check if the search page itself already has direct netdisk links
    direct = parse_detail_page_html(text, source, page_url=final_url, target_platforms=target_platforms)
    detail_urls = _extract_same_origin_detail_urls(text, final_url or search_url, limit=3)
    if not detail_urls or _stopped(stop):
        return direct
    remaining = deadline - time.monotonic()
    if remaining <= 0.25:
        return direct

    def _fetch_detail(idx: int, durl: str) -> tuple[int, list[NetdiskHit]]:
        if _stopped(stop):
            return idx, []
        left = deadline - time.monotonic()
        if left <= 0.2:
            return idx, []
        try:
            ds, dtext, dfinal = fn(
                durl,
                method="GET",
                headers={"Accept": "text/html,application/xhtml+xml", "Referer": final_url or search_url},
                proxy=proxy if source.needs_proxy else None,
                timeout=min(4.5, left),
                allow_private=False,
            )
            if ds == 200:
                return idx, parse_detail_page_html(dtext, source, page_url=dfinal, target_platforms=target_platforms)
        except Exception as exc:
            _log.debug(
                "netdisk_adapters: detail page fetch failed (%s): %s",
                urlsplit(durl).hostname or "",
                exc,
            )
        return idx, []

    hits = list(direct)
    if len(detail_urls) == 1:
        _, sub = _fetch_detail(0, detail_urls[0])
        hits.extend(sub)
        return hits

    gathered: list[tuple[int, list[NetdiskHit]]] = []
    pool = ThreadPoolExecutor(max_workers=min(3, len(detail_urls)))
    try:
        futs = [pool.submit(_fetch_detail, i, u) for i, u in enumerate(detail_urls)]
        try:
            for fut in as_completed(futs, timeout=max(0.25, deadline - time.monotonic())):
                try:
                    gathered.append(fut.result())
                except Exception:
                    continue
        except TimeoutError:
            pass
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    gathered.sort(key=lambda pair: pair[0])
    for _idx, sub_hits in gathered:
        hits.extend(sub_hits)
    return hits


# ---------------------------------------------------------------------------
# 2. Telegram Public Channel Web Preview (t.me/s/<channel>?q=...) adapter
# ---------------------------------------------------------------------------
class _TgChannelParser(HTMLParser):
    """Lightweight bounded parser for t.me/s/<channel> message cards."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.messages: list[dict] = []
        self._in_msg = False
        self._msg_depth = 0
        self._in_text = False
        self._text_depth = 0
        self._cur_parts: list[str] = []
        self._cur_links: list[str] = []
        self._cur_time = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k: (v or "") for k, v in attrs}
        cls = attr_map.get("class", "")
        if tag == "div" and "tgme_widget_message_wrap" in cls:
            self._in_msg = True
            self._msg_depth = 1
            self._cur_parts = []
            self._cur_links = []
            self._cur_time = ""
            return
        if not self._in_msg:
            return
        if tag == "div":
            self._msg_depth += 1
            if "tgme_widget_message_text" in cls:
                self._in_text = True
                self._text_depth = 1
                return
        if self._in_text:
            if tag == "div":
                self._text_depth += 1
            elif tag == "br":
                self._cur_parts.append("\n")
            elif tag == "a":
                href = attr_map.get("href", "").strip()
                if href.startswith(("http://", "https://", "magnet:")):
                    self._cur_links.append(href)
        if tag == "time" and attr_map.get("datetime"):
            self._cur_time = attr_map["datetime"].strip()

    def handle_endtag(self, tag: str) -> None:
        if not self._in_msg:
            return
        if tag == "div":
            if self._in_text:
                self._text_depth -= 1
                if self._text_depth <= 0:
                    self._in_text = False
            self._msg_depth -= 1
            if self._msg_depth <= 0:
                self._in_msg = False
                body = "".join(self._cur_parts).strip()
                if body or self._cur_links:
                    self.messages.append(
                        {"text": body, "links": list(dict.fromkeys(self._cur_links)), "datetime": self._cur_time}
                    )

    def handle_data(self, data: str) -> None:
        if self._in_text and data:
            self._cur_parts.append(data)


def _extract_title_from_post(text: str, fallback: str) -> str:
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if _URL_RE.fullmatch(s) or s.startswith(("http://", "https://", "magnet:")):
            continue
        cleaned = re.sub(r"^(?:名称|资源名称|片名|标题|软件名称|文件名称)\s*[:：]\s*", "", s).strip()
        cleaned = re.sub(r"^[#【\[🎬📦📁🔹🔸⭐🔥]+\s*", "", cleaned).strip()
        cleaned = _URL_RE.sub("", cleaned).strip(" :：-—")
        if len(cleaned) >= 2:
            return cleaned[:200]
    return fallback[:200]


def parse_tg_channel_html(
    html_text: str,
    channel: str,
    source: NetdiskSource,
    *,
    target_platforms: set[str] | None = None,
) -> list[NetdiskHit]:
    """Extract netdisk / magnet hits with per-line scoped access codes from t.me/s HTML."""
    parser = _TgChannelParser()
    parser.feed(html_text or "")
    hits: list[NetdiskHit] = []
    for msg in parser.messages:
        body = msg["text"]
        dt = _clean_dt(msg["datetime"])
        title = _extract_title_from_post(body, f"@{channel}")
        msg_size_hint = _extract_size_hint(body)

        # Scan line-by-line first so access codes stay strictly scoped to their own link
        seen_in_msg: set[str] = set()
        lines = body.splitlines()
        for idx, line in enumerate(lines):
            found_urls = _URL_RE.findall(line) + _MAGNET_RE.findall(line)
            if not found_urls:
                continue
            # Also peek next line if it contains only an access code (common TG post pattern)
            next_line = lines[idx + 1].strip() if idx + 1 < len(lines) else ""
            scope_text = line + ("\n" + next_line if (next_line and not _URL_RE.search(next_line)) else "")
            line_size = _extract_size_hint(scope_text) or msg_size_hint
            for raw_url in found_urls:
                cleaned_raw = _clean_share_url(raw_url)
                if not cleaned_raw:
                    continue
                plat = _resolve_adapter_platform("", cleaned_raw)
                if not plat or (target_platforms and plat not in target_platforms):
                    continue
                url, pwd = _clean_url_and_code(
                    cleaned_raw,
                    context=scope_text,
                    extract_code=(plat in ALL_NETDISK_FILTER_PLATFORMS),
                )
                if not url or url in seen_in_msg:
                    continue
                seen_in_msg.add(url)
                hits.append(
                    NetdiskHit(
                        platform=plat,
                        title=title,
                        url=url,
                        password=pwd,
                        size_text=line_size,
                        date_text=dt,
                        source_id=source.id,
                        source_name=source.name,
                        channel=f"tg:@{channel}",
                        sources=(f"{source.name}(@{channel})",),
                    )
                )

        # Anchor-only hrefs that weren't printed verbatim in text
        for href in msg["links"]:
            cleaned_raw = _clean_share_url(href)
            if not cleaned_raw:
                continue
            plat = normalize_platform("", cleaned_raw)
            if not plat or (target_platforms and plat not in target_platforms):
                continue
            url, pwd = _clean_url_and_code(
                cleaned_raw,
                context=body if len(msg["links"]) == 1 else "",
                extract_code=(plat in ALL_NETDISK_FILTER_PLATFORMS),
            )
            if not url or url in seen_in_msg:
                continue
            seen_in_msg.add(url)
            hits.append(
                NetdiskHit(
                    platform=plat,
                    title=title,
                    url=url,
                    password=pwd,
                    size_text=msg_size_hint,
                    date_text=dt,
                    source_id=source.id,
                    source_name=source.name,
                    channel=f"tg:@{channel}",
                    sources=(f"{source.name}(@{channel})",),
                )
            )
    return hits


def _search_tg_web(
    source: NetdiskSource,
    keyword: str,
    target_platforms: set[str],
    *,
    proxy: str | None,
    timeout: float,
    stop,
    fetcher: Callable | None,
) -> list[NetdiskHit]:
    if not source.channels:
        return []
    base = (source.endpoint or "https://t.me/s/").rstrip("/")
    fn = fetcher or _http_fetch
    all_hits: list[NetdiskHit] = []
    errors: list[str] = []
    q = quote(keyword, safe="")
    total_budget = min(float(timeout), 10.0) if fetcher is None else float(timeout)
    deadline = time.monotonic() + max(0.5, total_budget)
    for ch in source.channels:
        if _stopped(stop):
            break
        remaining = deadline - time.monotonic()
        if fetcher is None and remaining <= 0.25:
            break
        ch_clean = ch.strip().lstrip("@")
        if not ch_clean:
            continue
        url = f"{base}/{quote(ch_clean, safe='')}?q={q}"
        ch_timeout = min(total_budget, 5.0, max(0.5, remaining)) if fetcher is None else total_budget
        try:
            status, text, _ = fn(
                url,
                method="GET",
                proxy=proxy if source.needs_proxy else None,
                timeout=ch_timeout,
                allow_private=False,
            )
            if status == 200:
                all_hits.extend(parse_tg_channel_html(text, ch_clean, source, target_platforms=target_platforms))
            else:
                errors.append(f"@{ch_clean}: HTTP {status}")
        except Exception as exc:
            errors.append(f"@{ch_clean}: {exc}")
    if not all_hits and errors:
        raise RuntimeError(errors[0])
    return all_hits


# ---------------------------------------------------------------------------
# 3. GitHub Lanzou Public Software/Resource Index adapter (Phase 3)
# ---------------------------------------------------------------------------
def parse_github_lanzou_response(payload: dict, source: NetdiskSource) -> list[NetdiskHit]:
    """Extract Lanzou share links + access codes from GitHub repository search JSON."""
    if not isinstance(payload, dict):
        return []
    items = payload.get("items")
    if not isinstance(items, list):
        return []
    hits: list[NetdiskHit] = []
    for repo in items:
        if not isinstance(repo, dict):
            continue
        full_name = str(repo.get("full_name") or repo.get("name") or "").strip()
        desc = str(repo.get("description") or "").strip()
        homepage = str(repo.get("homepage") or "").strip()
        dt = str(repo.get("updated_at") or repo.get("pushed_at") or "").strip()
        if "T" in dt and len(dt) >= 16:
            dt = dt[:16].replace("T", " ")
        blob = f"{homepage}\n{desc}"
        urls = list(dict.fromkeys(_LANZOU_URL_RE.findall(blob)))
        if not urls:
            continue
        title = f"{full_name} — {desc[:90]}" if desc else full_name
        for url in urls:
            url_clean, pwd = _clean_url_and_code(url, context=f"{homepage}\n{desc}", extract_code=True)
            if not url_clean:
                continue
            hits.append(
                NetdiskHit(
                    platform="lanzou",
                    title=title or url_clean,
                    url=url_clean,
                    password=pwd,
                    date_text=dt,
                    source_id=source.id,
                    source_name=source.name,
                    channel=f"github:{full_name}" if full_name else "github",
                    sources=(source.name,),
                )
            )
    return hits


def _search_github_lanzou(
    source: NetdiskSource,
    keyword: str,
    target_platforms: set[str],
    *,
    proxy: str | None,
    timeout: float,
    fetcher: Callable | None,
) -> list[NetdiskHit]:
    if "lanzou" not in target_platforms:
        return []
    base = (source.endpoint or "https://api.github.com/search/repositories").strip()
    q = quote(f"{keyword} lanzou", safe="")
    sep = "&" if "?" in base else "?"
    url = f"{base}{sep}q={q}&sort=updated&per_page=20"
    headers = {"Accept": "application/vnd.github+json"}
    if source.token:
        headers["Authorization"] = f"Bearer {source.token}"
    fn = fetcher or _http_fetch
    status, text, _ = fn(url, method="GET", headers=headers, proxy=proxy, timeout=timeout, allow_private=False)
    if status >= 400:
        raise RuntimeError(f"GitHub API HTTP {status}")
    return parse_github_lanzou_response(json.loads(text), source)


# ---------------------------------------------------------------------------
# 4. Generic Custom JSON adapter
# ---------------------------------------------------------------------------
def parse_custom_json_response(
    payload: dict | list,
    source: NetdiskSource,
    *,
    target_platforms: set[str] | None = None,
) -> list[NetdiskHit]:
    if isinstance(payload, dict) and isinstance(payload.get("data"), dict) and "merged_by_type" in payload["data"]:
        return parse_pansou_response(payload, source, target_platforms=target_platforms)
    rows = payload
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, list):
            rows = data
        elif isinstance(data, dict):
            rows = data.get("list") or data.get("items") or data.get("results") or []
        else:
            rows = payload.get("list") or payload.get("items") or payload.get("results") or []
    if not isinstance(rows, list):
        return []
    hits: list[NetdiskHit] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        from .router import unwrap_share_url
        raw_url = unwrap_share_url(str(row.get("url") or row.get("link") or "").strip())
        cleaned_raw = _clean_share_url(raw_url)
        if not cleaned_raw:
            continue
        plat = _resolve_adapter_platform(str(row.get("platform") or row.get("type") or ""), cleaned_raw)
        if not plat or (target_platforms and plat not in target_platforms):
            continue
        title = str(row.get("title") or row.get("name") or row.get("note") or cleaned_raw).strip()
        raw_pwd = str(
            row.get("password")
            or row.get("pwd")
            or row.get("code")
            or row.get("extract_code")
            or row.get("passcode")
            or ""
        ).strip()
        url, pwd = _clean_url_and_code(
            cleaned_raw,
            explicit_pwd=raw_pwd,
            context=title,
            extract_code=(plat in ALL_NETDISK_FILTER_PLATFORMS),
        )
        if not url:
            continue
        raw_sz = row.get("size_bytes") if row.get("size_bytes") is not None else (row.get("size") or row.get("size_text"))
        sb = parse_size_bytes(raw_sz) if raw_sz is not None else None
        sz_txt = format_size_compact(sb) if sb is not None else (str(row.get("size") or row.get("size_text") or "").strip() or _extract_size_hint(title))
        hits.append(
            NetdiskHit(
                platform=plat,
                title=title,
                url=url,
                password=pwd,
                size_text=sz_txt,
                size_bytes=sb,
                date_text=_clean_dt(str(row.get("datetime") or row.get("date") or row.get("time") or "")),
                source_id=source.id,
                source_name=source.name,
                channel=str(row.get("source") or row.get("channel") or "").strip(),
                sources=(source.name,),
            )
        )
    return hits


def _search_custom_json(
    source: NetdiskSource,
    keyword: str,
    target_platforms: set[str],
    *,
    proxy: str | None,
    timeout: float,
    fetcher: Callable | None,
) -> list[NetdiskHit]:
    tmpl = source.endpoint.strip()
    if not tmpl:
        raise ValueError("自定义 JSON 源未配置接口地址")
    q = quote(keyword, safe="")
    url = tmpl.replace("{keyword}", q) if "{keyword}" in tmpl else f"{tmpl}{'&' if '?' in tmpl else '?'}kw={q}"
    headers = {"Accept": "application/json"}
    if source.token:
        headers["Authorization"] = f"Bearer {source.token}"
    fn = fetcher or _http_fetch
    status, text, _ = fn(
        url,
        method="GET",
        headers=headers,
        proxy=proxy if source.needs_proxy else None,
        timeout=timeout,
        allow_private=True,
    )
    if status >= 400:
        raise RuntimeError(f"HTTP {status}")
    return parse_custom_json_response(json.loads(text), source, target_platforms=target_platforms)


# ---------------------------------------------------------------------------
# 5. RSS 2.0 / Atom XML Feed Netdisk & Magnet Adapter
# ---------------------------------------------------------------------------
_UNSAFE_XML_DECL_RE = re.compile(r"<!(?:DOCTYPE|ENTITY)[^>]*>", re.I | re.S)


def parse_rss_atom_response(
    xml_text: str,
    source: NetdiskSource,
    *,
    target_platforms: set[str] | None = None,
    keyword: str = "",
) -> list[NetdiskHit]:
    """Extract netdisk / magnet links from bounded RSS 2.0 or Atom XML feeds."""
    raw = _UNSAFE_XML_DECL_RE.sub("", (xml_text or "").strip())
    if not raw:
        return []
    try:
        root = ET.fromstring(raw[: _MAX_BODY_BYTES])
    except ET.ParseError:
        return []

    def _local(tag: str) -> str:
        return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()

    entries = [el for el in root.iter() if _local(el.tag) in ("item", "entry")][:120]
    kw = (keyword or "").strip().casefold()
    need_kw_filter = bool(kw) and "{keyword}" not in (source.endpoint or "") and "?s=" not in (source.endpoint or "")
    hits: list[NetdiskHit] = []
    seen_urls: set[str] = set()
    for node in entries:
        title = ""
        dt = ""
        link_url = ""
        blobs: list[str] = []
        for ch in node:
            lt = _local(ch.tag)
            txt = (ch.text or "").strip()
            if lt == "title" and not title:
                title = html.unescape(_HTML_TAG_RE.sub(" ", txt)).strip()
            elif lt in ("pubdate", "updated", "published") and not dt:
                dt = _clean_dt(txt)
            elif lt == "link":
                href = (ch.attrib.get("href") or txt or "").strip()
                if href:
                    link_url = href
                    blobs.append(href)
            elif lt == "enclosure":
                eu = (ch.attrib.get("url") or "").strip()
                if eu:
                    blobs.append(eu)
            elif lt in ("description", "summary", "content", "encoded"):
                if txt:
                    blobs.append(txt)
        body_raw = "\n".join(blobs)
        plain = html.unescape(_HTML_TAG_RE.sub(" ", body_raw))
        if need_kw_filter and kw not in f"{title} {plain}".casefold():
            continue
        clean_dt = _clean_dt(dt)
        sub_hits = _extract_article_netdisk_hits(
            body_raw + (f"\n{link_url}" if link_url else ""),
            title=title,
            date_text=clean_dt,
            source=source,
            channel=f"rss:{source.id}",
            target_platforms=target_platforms,
        )
        for sh in sub_hits:
            if sh.url not in seen_urls:
                seen_urls.add(sh.url)
                hits.append(sh)
    return hits


def _search_rss_atom_web(
    source: NetdiskSource,
    keyword: str,
    target_platforms: set[str],
    *,
    proxy: str | None,
    timeout: float,
    fetcher: Callable | None,
) -> list[NetdiskHit]:
    tmpl = source.endpoint.strip()
    if not tmpl:
        raise ValueError("RSS 源未配置订阅地址")
    q = quote(keyword, safe="")
    url = tmpl.replace("{keyword}", q) if "{keyword}" in tmpl else tmpl
    fn = fetcher or _http_fetch
    status, text, _ = fn(
        url,
        method="GET",
        headers={"Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml"},
        proxy=proxy if source.needs_proxy else None,
        timeout=min(timeout, 12.0),
        allow_private=True,
    )
    if status >= 400:
        raise RuntimeError(f"RSS HTTP {status}")
    return parse_rss_atom_response(text, source, target_platforms=target_platforms, keyword=keyword)


# ---------------------------------------------------------------------------
# 6. Discourse Forum JSON (/search.json?q=... or /latest.json) Adapter
# ---------------------------------------------------------------------------
def parse_discourse_response(
    payload: dict,
    source: NetdiskSource,
    *,
    target_platforms: set[str] | None = None,
) -> list[NetdiskHit]:
    """Extract netdisk shares from Discourse /search.json or /latest.json API responses."""
    if not isinstance(payload, dict):
        return []
    topics_by_id: dict[int, dict] = {}
    for t in payload.get("topics") or ():
        if isinstance(t, dict) and t.get("id") is not None:
            topics_by_id[int(t["id"])] = t
    topic_list = ((payload.get("topic_list") or {}).get("topics") or []) if isinstance(payload.get("topic_list"), dict) else []
    posts = list(payload.get("posts") or [])

    records: list[tuple[str, str, str]] = []
    for p in posts:
        if not isinstance(p, dict):
            continue
        tid = p.get("topic_id")
        topic = topics_by_id.get(int(tid)) if tid is not None else {}
        title = str((topic or {}).get("title") or (topic or {}).get("fancy_title") or p.get("blurb") or "").strip()
        dt = _clean_dt(str(p.get("created_at") or (topic or {}).get("last_posted_at") or ""))
        blob = f"{p.get('blurb') or ''}\n{p.get('cooked') or ''}\n{title}"
        records.append((title, dt, blob))
    for t in topic_list:
        if not isinstance(t, dict):
            continue
        title = str(t.get("title") or t.get("fancy_title") or "").strip()
        dt = _clean_dt(str(t.get("last_posted_at") or t.get("created_at") or ""))
        blob = f"{title}\n{t.get('excerpt') or ''}"
        records.append((title, dt, blob))

    hits: list[NetdiskHit] = []
    seen_urls: set[str] = set()
    for title, dt, blob in records:
        sub_hits = _extract_article_netdisk_hits(
            blob,
            title=title,
            date_text=dt,
            source=source,
            channel=f"discourse:{source.id}",
            target_platforms=target_platforms,
        )
        for sh in sub_hits:
            if sh.url not in seen_urls:
                seen_urls.add(sh.url)
                hits.append(sh)
    return hits


def _search_discourse_api(
    source: NetdiskSource,
    keyword: str,
    target_platforms: set[str],
    *,
    proxy: str | None,
    timeout: float,
    fetcher: Callable | None,
) -> list[NetdiskHit]:
    tmpl = source.endpoint.strip()
    if not tmpl:
        raise ValueError("Discourse 源未配置接口地址")
    q = quote(keyword, safe="")
    url = tmpl.replace("{keyword}", q) if "{keyword}" in tmpl else f"{tmpl}{'&' if '?' in tmpl else '?'}q={q}"
    headers = {"Accept": "application/json"}
    if source.token:
        headers["Api-Key"] = source.token
    fn = fetcher or _http_fetch
    status, text, _ = fn(
        url,
        method="GET",
        headers=headers,
        proxy=proxy if source.needs_proxy else None,
        timeout=min(timeout, 12.0),
        allow_private=True,
    )
    if status >= 400:
        raise RuntimeError(f"Discourse HTTP {status}")
    return parse_discourse_response(json.loads(text), source, target_platforms=target_platforms)


# ---------------------------------------------------------------------------
# Concurrent Orchestrator (Two-Wave Fast-First + 15-min Runtime Dead-Source Breaker)
# ---------------------------------------------------------------------------
_WAVE1_FAST_KINDS: frozenset[str] = frozenset({"wp_json", "discourse_api", "rss_atom_web", "custom_json"})
_RUNTIME_DEAD_BREAKER = NetdiskSourceCircuitBreaker(
    fail_threshold=3,
    cooldown_seconds=DEAD_SOURCE_COOLDOWN_SECS,
)
_RUNTIME_BREAKER_PYTEST_KEY = ""


def _get_runtime_dead_breaker() -> NetdiskSourceCircuitBreaker:
    global _RUNTIME_BREAKER_PYTEST_KEY
    cur_test = os.environ.get("PYTEST_CURRENT_TEST", "")
    if cur_test:
        test_id = cur_test.split(" ", 1)[0]
        if test_id != _RUNTIME_BREAKER_PYTEST_KEY:
            _RUNTIME_BREAKER_PYTEST_KEY = test_id
            _RUNTIME_DEAD_BREAKER.reset()
    return _RUNTIME_DEAD_BREAKER


def reset_runtime_dead_breaker() -> None:
    """Clear process-local runtime dead-source cooldown entries."""
    _RUNTIME_DEAD_BREAKER.reset()


def search_netdisk_sources(
    sources: tuple[NetdiskSource, ...] | list[NetdiskSource],
    keyword: str,
    *,
    platforms: set[str] | tuple[str, ...] | None = None,
    proxy: str | None = None,
    proxy_provider: Callable | None = None,
    stop=None,
    timeout: float = 20.0,
    per_adapter_timeout: float | None = None,
    fetcher: Callable | None = None,
    on_partial: Callable[[tuple[NetdiskHit, ...], dict[str, dict]], None] | None = None,
    circuit_breaker: NetdiskSourceCircuitBreaker | None = None,
    explicit_retry: bool = False,
    retry_source_ids: Iterable[str] | None = None,
) -> tuple[tuple[NetdiskHit, ...], dict[str, dict]]:
    """Run all enabled netdisk sources in parallel and return (merged_hits, per_source_states).

    When ``on_partial`` is supplied, it is invoked after each source finishes with the
    deduplicated snapshot so fast Wave-1 sources render immediately without waiting on slower ones.
    """
    kw = (keyword or "").strip()
    if not kw:
        return (), {}
    wanted = set(platforms) if platforms else set(ALL_SEARCH_PLATFORMS)
    enabled = [s for s in sources if s.enabled and (set(s.platforms) & wanted)]
    if not enabled:
        return (), {}

    rt_breaker = _get_runtime_dead_breaker() if circuit_breaker is None else None
    states: dict[str, dict] = {}
    retry_ids = set(retry_source_ids) if retry_source_ids else set()
    is_single = len(enabled) == 1
    runnable: list[NetdiskSource] = []
    for src in enabled:
        allow_manual = (explicit_retry and is_single) or (src.id in retry_ids)
        rt_key = f"{src.id}@{src.endpoint}"
        if circuit_breaker is not None and not circuit_breaker.try_acquire(src.id, explicit_retry=allow_manual):
            snap = circuit_breaker.snapshot(src.id)
            rem = max(1, int(round(float(snap.get("cooldown_remaining_s", 0.0) or 0.0))))
            states[src.id] = {
                "state": "open_circuit",
                "count": 0,
                "error": f"源故障已自动熔断冷却中（约 {rem} 秒后自动试探）",
                "circuit_status": "open_circuit",
            }
        elif rt_breaker is not None and not rt_breaker.try_acquire(rt_key, explicit_retry=allow_manual):
            snap = rt_breaker.snapshot(rt_key)
            rem = max(1, int(round(float(snap.get("cooldown_remaining_s", 0.0) or 0.0))))
            states[src.id] = {
                "state": "open_circuit",
                "count": 0,
                "error": f"死源已自动熔断冷却跳过（约 {rem} 秒后自动试探）",
                "circuit_status": "open_circuit",
            }
        else:
            runnable.append(src)

    if not runnable:
        if on_partial is not None and not _stopped(stop):
            try:
                on_partial((), dict(states))
            except Exception as exc:
                _log.debug("netdisk_adapters: on_partial callback failed (no runnable sources): %s", exc)
        return (), states

    # Wave-1 fast single-hop JSON/RSS sources dispatch ahead of Wave-2 multi-hop scrapers
    runnable_ordered = [
        src
        for _idx, src in sorted(
            enumerate(runnable),
            key=lambda pair: (0 if pair[1].kind in _WAVE1_FAST_KINDS else 1, pair[0]),
        )
    ]

    lease = None
    active_proxy = proxy
    if any(s.needs_proxy for s in runnable_ordered) and not active_proxy and proxy_provider is not None:
        try:
            lease = proxy_provider()
            if lease is not None and getattr(lease, "endpoint", None):
                active_proxy = lease.endpoint
        except Exception:
            lease = None

    collected: list[NetdiskHit] = []
    if per_adapter_timeout is not None:
        adapter_timeout = max(0.05, float(per_adapter_timeout))
        wall_budget = max(0.1, adapter_timeout + 0.35)
    elif fetcher is None:
        adapter_timeout = max(0.2, min(float(timeout), _LIVE_ADAPTER_TIMEOUT_S))
        wall_budget = max(0.25, min(float(timeout), _LIVE_WALL_BUDGET_S))
    elif float(timeout) <= 3.0:
        adapter_timeout = max(0.05, float(timeout))
        wall_budget = max(0.1, float(timeout))
    else:
        adapter_timeout = min(float(timeout), 10.5) if len(runnable_ordered) > 1 else float(timeout)
        wall_budget = min(float(timeout), 12.0) if len(runnable_ordered) > 1 else float(timeout) + 2.0

    def _run_one(src: NetdiskSource) -> tuple[str, list[NetdiskHit], str, str]:
        t0 = time.monotonic()
        rt_key = f"{src.id}@{src.endpoint}"
        if _stopped(stop):
            if circuit_breaker is not None:
                circuit_breaker.release_probe(src.id)
                return src.id, [], "cancelled", circuit_breaker.status(src.id)
            if rt_breaker is not None:
                rt_breaker.release_probe(rt_key)
            return src.id, [], "cancelled", ""
        if src.needs_proxy and not active_proxy and fetcher is None:
            if circuit_breaker is not None:
                circuit_breaker.release_probe(src.id)
                return src.id, [], "needs_proxy", circuit_breaker.status(src.id)
            if rt_breaker is not None:
                rt_breaker.release_probe(rt_key)
            return src.id, [], "needs_proxy", ""
        src_targets = wanted & set(src.platforms)
        try:
            if src.kind == "pansearch_web":
                res = _search_pansearch_web(src, kw, src_targets, proxy=active_proxy, timeout=adapter_timeout, fetcher=fetcher)
            elif src.kind == "pansou_api":
                res = _search_pansou(src, kw, src_targets, proxy=active_proxy, timeout=adapter_timeout, fetcher=fetcher)
            elif src.kind == "wp_json":
                res = _search_wp_json(src, kw, src_targets, proxy=active_proxy, timeout=adapter_timeout, fetcher=fetcher)
            elif src.kind == "html_detail_web":
                res = _search_html_detail_web(src, kw, src_targets, proxy=active_proxy, timeout=adapter_timeout, stop=stop, fetcher=fetcher)
            elif src.kind == "tg_web":
                if not src.channels:
                    if circuit_breaker is not None:
                        circuit_breaker.release_probe(src.id)
                        return src.id, [], "no_channels", circuit_breaker.status(src.id)
                    if rt_breaker is not None:
                        rt_breaker.release_probe(rt_key)
                    return src.id, [], "no_channels", ""
                res = _search_tg_web(src, kw, src_targets, proxy=active_proxy, timeout=adapter_timeout, stop=stop, fetcher=fetcher)
            elif src.kind == "github_lanzou":
                res = _search_github_lanzou(src, kw, src_targets, proxy=active_proxy, timeout=adapter_timeout, fetcher=fetcher)
            elif src.kind == "custom_json":
                res = _search_custom_json(src, kw, src_targets, proxy=active_proxy, timeout=adapter_timeout, fetcher=fetcher)
            elif src.kind == "rss_atom_web":
                res = _search_rss_atom_web(src, kw, src_targets, proxy=active_proxy, timeout=adapter_timeout, fetcher=fetcher)
            elif src.kind == "discourse_api":
                res = _search_discourse_api(src, kw, src_targets, proxy=active_proxy, timeout=adapter_timeout, fetcher=fetcher)
            else:
                err_msg = f"不支持的源类型: {src.kind}"
                c_st = circuit_breaker.record_failure(src.id, err_msg) if circuit_breaker is not None else ""
                return src.id, [], err_msg, c_st
            c_st = ""
            elapsed_ms = max(0, int(round((time.monotonic() - t0) * 1000)))
            if circuit_breaker is not None:
                c_st = circuit_breaker.record_success(src.id, latency_ms=elapsed_ms)
            elif rt_breaker is not None:
                rt_breaker.record_success(rt_key, latency_ms=elapsed_ms)
            return src.id, res, "", c_st
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}" if isinstance(exc, OSError) and type(exc).__name__ not in str(exc) else str(exc)
            c_st = ""
            timed_out = any(tok in err_msg.lower() for tok in ("timed out", "timeout", "超时"))
            if circuit_breaker is not None:
                c_st = circuit_breaker.record_failure(src.id, error=err_msg, is_timeout=timed_out)
            elif rt_breaker is not None and is_dead_source_error(err_msg):
                c_st = rt_breaker.record_failure(rt_key, error=err_msg, is_timeout=False)
            return src.id, [], err_msg, c_st

    pool = ThreadPoolExecutor(max_workers=min(24, len(runnable_ordered)))
    try:
        fut_to_src = {pool.submit(_run_one, src): src for src in runnable_ordered}
        try:
            for fut in as_completed(fut_to_src, timeout=wall_budget):
                if _stopped(stop):
                    break
                sid, res, err, c_st = fut.result()
                if err == "needs_proxy":
                    st = {"state": "needs_proxy", "count": 0, "error": "未开启代理，已自动跳过"}
                elif err == "no_channels":
                    st = {"state": "skipped", "count": 0, "error": "尚未填写频道列表"}
                elif err:
                    st = {"state": "error" if err != "cancelled" else "cancelled", "count": 0, "error": err}
                else:
                    st = {"state": "ok", "count": len(res), "error": ""}
                    collected.extend(res)
                if c_st:
                    st["circuit_status"] = c_st
                states[sid] = st
                if on_partial is not None and not _stopped(stop):
                    try:
                        on_partial(merge_netdisk_hits(collected), dict(states))
                    except Exception as exc:
                        _log.debug("netdisk_adapters: on_partial callback failed: %s", exc)
        except TimeoutError:
            for fut, src in fut_to_src.items():
                if src.id in states:
                    continue
                if fut.done():
                    try:
                        sid, res, err, c_st = fut.result(timeout=0)
                        st = {"state": "error" if err else "ok", "count": 0 if err else len(res), "error": err}
                        if not err:
                            collected.extend(res)
                        if c_st:
                            st["circuit_status"] = c_st
                        states[sid] = st
                        continue
                    except Exception as exc:
                        _log.debug("netdisk_adapters: late future result ignored for %s: %s", src.id, exc)
                timeout_msg = "单源检索超时，已自动隔离跳过"
                c_st = (
                    circuit_breaker.record_failure(src.id, error=timeout_msg, is_timeout=True)
                    if circuit_breaker is not None
                    else ""
                )
                st = {"state": "error", "count": 0, "error": timeout_msg}
                if c_st:
                    st["circuit_status"] = c_st
                states[src.id] = st
            if on_partial is not None and not _stopped(stop):
                try:
                    on_partial(merge_netdisk_hits(collected), dict(states))
                except Exception as exc:
                    _log.debug("netdisk_adapters: on_partial callback failed after timeout: %s", exc)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
        if lease is not None and callable(getattr(lease, "release", None)):
            try:
                lease.release()
            except Exception as exc:
                _log.debug("netdisk_adapters: proxy lease release failed: %s", exc)

    return merge_netdisk_hits(collected), states


# ---------------------------------------------------------------------------
# Link Validity Pre-Check (Phase 3 / v0.63 unified probe)
# ---------------------------------------------------------------------------
def check_netdisk_link_validity(
    hit: NetdiskHit,
    *,
    proxy: str | None = None,
    timeout: float = 8.0,
    fetcher: Callable | None = None,
) -> str:
    """Lightweight, non-bypassing validity check backed by share_probe."""
    url = (hit.url or "").strip()
    if not url or not url.startswith(("http://", "https://")) or _is_private_or_loopback_host(url):
        return VALIDITY_UNKNOWN
    return probe_netdisk_hit(
        hit,
        proxy=proxy,
        timeout=timeout,
        fetcher=fetcher,
    ).validity
