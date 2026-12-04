"""JavBangers site adapter for 聚合视频 (vhub).

Pure Python stdlib + ``vhub_models`` (zero ``PySide6`` / ``QtWebEngine`` /
``bs4`` / ``lxml`` dependencies) so it works identically on Full and Lite builds.

Parses JavBangers KVS catalog HTML (categories, search, pagination, video cards)
and KVS ``flashvars`` detail HTML (including ``function/0/`` + ``license_code``
URL deobfuscation) into multi-quality MP4 :class:`VhubStreamCandidate` entries
with the required ``Referer`` and ``User-Agent`` playback headers.
"""
from __future__ import annotations

from html import unescape as html_unescape
from html.parser import HTMLParser
import re
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

from ..vhub_models import (
    DEFAULT_DESKTOP_UA,
    VhubCatalogPage,
    VhubCategory,
    VhubChallengeError,
    VhubSiteAdapter,
    VhubStreamCandidate,
    VhubStreamResult,
    VhubVideoItem,
    detect_challenge_kind,
    extract_av_code,
    is_direct_media_url,
    is_hls_url,
    normalize_relative_url,
    validate_vhub_url,
)

try:
    from ..vhub_models import is_compliant_vhub_text
except ImportError:
    _COMPLIANCE_BLOCK_RE = re.compile(
        r"偷拍|针孔|厕拍|街拍偷|迷奸|强奸|未成年|幼女|萝莉|儿童|小学生|中学生|高中生|乱伦|兽交|人兽|暗网",
        re.IGNORECASE,
    )
    _NON_VIDEO_CATEGORY_RE = re.compile(r"小说|美图|图片|资讯", re.IGNORECASE)

    def is_compliant_vhub_text(text: str, *, is_category: bool = False) -> bool:
        raw = str(text or "").strip()
        if not raw:
            return True
        if _COMPLIANCE_BLOCK_RE.search(raw):
            return False
        if is_category and _NON_VIDEO_CATEGORY_RE.search(raw):
            return False
        return True

JAVBANGERS_CATEGORIES: tuple[VhubCategory, ...] = (
    VhubCategory("latest", "最新更新", "/latest-updates/"),
    VhubCategory("top-rated", "高分精选", "/top-rated/"),
    VhubCategory("most-popular", "热门排行", "/most-popular/"),
    VhubCategory("uncensored", "无码专区", "/categories/uncensored/"),
    VhubCategory("english-sub", "字幕专区", "/categories/english-subtitled/"),
)

_CATEGORY_MAP: dict[str, VhubCategory] = {cat.key: cat for cat in JAVBANGERS_CATEGORIES}

_WS_RE = re.compile(r"\s+")
_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_VIDEO_ID_PATH_RE = re.compile(r"/video/(\d+)(?:/|$)")
_DURATION_RE = re.compile(r"\b(\d{1,3}:\d{2}(?::\d{2})?)\b")
_MGS_CODE_RE = re.compile(r"(?<![A-Za-z0-9])(\d{2,3}[A-Z]{2,6}-\d{2,5})(?![A-Za-z0-9])", re.IGNORECASE)
_NON_MEDIA_EXT_RE = re.compile(
    r"\.(?:jpe?g|png|gif|webp|avif|svg|ico|css|m?js|woff2?|ttf|eot|html?|php|json|xml|txt)$",
    re.IGNORECASE,
)
_KVS_URL_KEY_RE = re.compile(r"^video_(?:url|alt_url(\d*))$")
_RES_HEIGHT_RE = re.compile(r"(?:^|[^0-9])(2160|1440|1080|720|540|480|360|240)p?(?:[^0-9]|$)", re.IGNORECASE)
_FLASHVARS_START_RE = re.compile(r"\bflashvars\s*=\s*\{")
_FLASHVARS_ASSIGN_RE = re.compile(
    r"""\bflashvars(?:\.([A-Za-z_]\w*)|\[['"]([A-Za-z_]\w*)['"]\])\s*=\s*(['"])((?:\\.|(?!\3).)*)\3""",
    re.DOTALL,
)
_CANONICAL_RE = re.compile(
    r"""<link\b[^>]*(?:rel=["']canonical["'][^>]*href=["']([^"']+)["']|href=["']([^"']+)["'][^>]*rel=["']canonical["'])""",
    re.IGNORECASE,
)
_OG_TITLE_RE = re.compile(
    r"""<meta\b[^>]*(?:property=["']og:title["'][^>]*content=["']([^"']+)["']|content=["']([^"']+)["'][^>]*property=["']og:title["'])""",
    re.IGNORECASE,
)
_H1_RE = re.compile(r"<h1\b[^>]*>(.*?)</h1>", re.IGNORECASE | re.DOTALL)
_TITLE_RE = re.compile(r"<title\b[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_SOURCE_TAG_RE = re.compile(
    r"""<(?:source|video)\b[^>]*\bsrc=["']([^"']+)["'][^>]*>""",
    re.IGNORECASE,
)
_LOGIN_OR_GATE_PATH_RE = re.compile(r"/(?:login|signup|register|login-required)(?:/|$)", re.IGNORECASE)
_AD_HOST_RE = re.compile(
    r"(?:xlviirdr|mnaspm|exoclick|exosrv|realsrv|magsrv|juicyads|trafficjunky|tsyndicate|"
    r"popads|popcash|adsterra|stripchat|chaturbate|doubleclick|googlesyndication|clickadu)",
    re.IGNORECASE,
)
_PREVIEW_ATTRS: tuple[str, ...] = (
    "data-preview",
    "data-video-preview",
    "data-preview-url",
    "data-trailer",
    "data-mp4",
)
_COVER_ATTRS: tuple[str, ...] = (
    "data-original",
    "data-src",
    "data-webp",
    "data-lazy-src",
    "src",
)
_PAG_NEXT_NUM_RE = re.compile(r"(?:from:0*(\d+)\b|/(\d+)/?$)")


def _clean_text(raw: Any, *, max_len: int = 200) -> str:
    txt = html_unescape(_TAG_STRIP_RE.sub("", str(raw or ""))).strip()
    return _WS_RE.sub(" ", txt)[:max_len]


def _extract_jav_code(text: str) -> str:
    raw = str(text or "").strip()
    if not raw:
        return ""
    code = extract_av_code(raw)
    if code:
        return code
    m = _MGS_CODE_RE.search(raw)
    return m.group(1).upper() if m else ""


def _is_ad_or_non_media_url(url: str) -> bool:
    sp = urlsplit(str(url or "").strip())
    host = (sp.hostname or "").lower()
    path = (sp.path or "").lower()
    if not host:
        return True
    if _AD_HOST_RE.search(host):
        return True
    if _LOGIN_OR_GATE_PATH_RE.search(path):
        return True
    if _NON_MEDIA_EXT_RE.search(path):
        return True
    return False


def _is_playable_kvs_url(url: str) -> bool:
    if _is_ad_or_non_media_url(url):
        return False
    sp = urlsplit(url)
    path = (sp.path or "").lower()
    return is_direct_media_url(url) or "/get_file/" in path


def _kvs_license_token(license_code: str) -> list[int]:
    """Derive the 32-digit KVS permutation token from ``flashvars.license_code``."""
    code = str(license_code or "").replace("$", "").strip()
    if not code or not code.isdigit():
        return []
    values = [int(ch) for ch in code]
    mod = code.replace("0", "1")
    center = len(mod) // 2
    front = int(mod[: center + 1])
    back = int(mod[center:])
    diff = str(4 * abs(front - back))[: center + 1]
    token: list[int] = []
    for idx, ch in enumerate(diff):
        cur = int(ch)
        for offset in range(4):
            if idx + offset < len(values):
                token.append((values[idx + offset] + cur) % 10)
    return token


def decode_kvs_url(raw_url: str, license_code: str = "") -> str:
    """Decode a KVS ``function/0/`` obfuscated media URL using ``license_code``.

    Plain (unobfuscated) URLs are returned unchanged.
    """
    text = str(raw_url or "").strip()
    if not text.startswith("function/0/"):
        return text
    stripped = text[len("function/0/") :]
    token = _kvs_license_token(license_code)
    if len(token) < 32:
        return stripped

    parsed = urlsplit(stripped)
    parts = parsed.path.split("/")
    if len(parts) <= 3 or len(parts[3]) < 32:
        return stripped

    hash_len = 32
    hash_prefix = parts[3][:hash_len]
    indices = list(range(hash_len))
    accum = 0
    for src in range(hash_len - 1, -1, -1):
        accum += token[src]
        dest = (src + accum) % hash_len
        indices[src], indices[dest] = indices[dest], indices[src]

    parts[3] = "".join(hash_prefix[idx] for idx in indices) + parts[3][hash_len:]
    return urlunsplit(parsed._replace(path="/".join(parts)))


def _unescape_js_string(raw: str) -> str:
    out: list[str] = []
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch == "\\" and i + 1 < n:
            nxt = raw[i + 1]
            if nxt == "n":
                out.append("\n")
                i += 2
            elif nxt == "r":
                out.append("\r")
                i += 2
            elif nxt == "t":
                out.append("\t")
                i += 2
            elif nxt == "u" and i + 5 < n:
                hex_part = raw[i + 2 : i + 6]
                try:
                    out.append(chr(int(hex_part, 16)))
                    i += 6
                    continue
                except ValueError:
                    out.append(nxt)
                    i += 2
            elif nxt == "x" and i + 3 < n:
                hex_part = raw[i + 2 : i + 4]
                try:
                    out.append(chr(int(hex_part, 16)))
                    i += 4
                    continue
                except ValueError:
                    out.append(nxt)
                    i += 2
            else:
                out.append(nxt)
                i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _extract_js_object_body(doc: str, open_brace_idx: int) -> str:
    """Return the substring inside balanced ``{ ... }`` starting at ``open_brace_idx``."""
    n = len(doc)
    if open_brace_idx < 0 or open_brace_idx >= n or doc[open_brace_idx] != "{":
        return ""
    depth = 0
    in_quote = ""
    i = open_brace_idx
    while i < n:
        ch = doc[i]
        if in_quote:
            if ch == "\\":
                i += 2
                continue
            if ch == in_quote:
                in_quote = ""
        else:
            if ch in ("'", '"'):
                in_quote = ch
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return doc[open_brace_idx + 1 : i]
        i += 1
    return ""


def _parse_js_object_kv(body: str) -> dict[str, str]:
    """Parse flat ``key: value`` pairs from a JS object literal body."""
    result: dict[str, str] = {}
    n = len(body)
    i = 0
    while i < n:
        # Skip whitespace, commas, and line/block comments
        while i < n and body[i] in " \t\r\n,":
            i += 1
        if i >= n:
            break
        if body[i : i + 2] == "//":
            nl = body.find("\n", i + 2)
            i = n if nl < 0 else nl + 1
            continue
        if body[i : i + 2] == "/*":
            end_c = body.find("*/", i + 2)
            i = n if end_c < 0 else end_c + 2
            continue

        # Parse key (quoted or bare identifier)
        if body[i] in ("'", '"'):
            q = body[i]
            i += 1
            k_start = i
            while i < n and body[i] != q:
                if body[i] == "\\":
                    i += 2
                else:
                    i += 1
            key = _unescape_js_string(body[k_start:i]).strip()
            i += 1
        else:
            k_start = i
            while i < n and (body[i].isalnum() or body[i] in "_$-"):
                i += 1
            key = body[k_start:i].strip()

        while i < n and body[i] in " \t\r\n":
            i += 1
        if not key or i >= n or body[i] != ":":
            # Skip to next comma to recover cleanly
            nxt_comma = body.find(",", i)
            i = n if nxt_comma < 0 else nxt_comma + 1
            continue
        i += 1  # consume ':'
        while i < n and body[i] in " \t\r\n":
            i += 1
        if i >= n:
            break

        # Parse value
        if body[i] in ("'", '"'):
            q = body[i]
            i += 1
            v_start = i
            while i < n and body[i] != q:
                if body[i] == "\\":
                    i += 2
                else:
                    i += 1
            val = _unescape_js_string(body[v_start:i])
            i += 1
            result[key] = val
        elif body[i] in "{[":
            open_ch = body[i]
            close_ch = "}" if open_ch == "{" else "]"
            depth = 0
            in_q = ""
            while i < n:
                c = body[i]
                if in_q:
                    if c == "\\":
                        i += 2
                        continue
                    if c == in_q:
                        in_q = ""
                else:
                    if c in ("'", '"'):
                        in_q = c
                    elif c == open_ch:
                        depth += 1
                    elif c == close_ch:
                        depth -= 1
                        if depth == 0:
                            i += 1
                            break
                i += 1
        else:
            v_start = i
            while i < n and body[i] not in ",\r\n}":
                i += 1
            result[key] = body[v_start:i].strip()
    return result


def parse_kvs_flashvars(html: str) -> dict[str, str]:
    """Extract all KVS ``flashvars`` key/value strings from detail HTML."""
    doc = str(html or "")
    vars_map: dict[str, str] = {}
    for m in _FLASHVARS_START_RE.finditer(doc):
        body = _extract_js_object_body(doc, m.end() - 1)
        if body:
            parsed = _parse_js_object_kv(body)
            vars_map.update(parsed)
    for m in _FLASHVARS_ASSIGN_RE.finditer(doc):
        key = (m.group(1) or m.group(2) or "").strip()
        if key:
            vars_map[key] = _unescape_js_string(m.group(4))
    return vars_map


def _classify_kvs_quality(url: str, label_hint: str, *, is_hd_flag: bool, alt_rank: int) -> tuple[int, str, str]:
    """Return ``(sort_height, display_label, quality_code)`` for a KVS MP4 stream."""
    raw_label = _clean_text(label_hint, max_len=24)
    low_label = raw_label.lower()
    combined = f"{raw_label} {urlsplit(url).path}".lower()

    height = 0
    if "4k" in low_label or "uhd" in low_label:
        height = 2160
    else:
        m = _RES_HEIGHT_RE.search(combined)
        if m:
            height = int(m.group(1))
        elif "4k" in combined or "uhd" in combined:
            height = 2160

    if height >= 2160:
        return (2160, raw_label or "4K", "4K")
    if height >= 1440:
        return (1440, raw_label or "1440p", "1440P")
    if height >= 1080:
        return (1080, raw_label or "1080p", "1080P")
    if height >= 720:
        return (720, raw_label or "720p", "720P")
    if height >= 540:
        return (540, raw_label or "540p", "540P")
    if height >= 480:
        return (480, raw_label or "480p", "480P")
    if height >= 360:
        return (360, raw_label or "360p", "360P")
    if height >= 240:
        return (240, raw_label or "240p", "240P")
    if is_hd_flag or "hd" in low_label or "hq" in low_label:
        return (720 + alt_rank, raw_label or "HD", "HD")
    return (480 + alt_rank, raw_label or "MP4 高清", "HD")


def _extract_canonical_url(doc: str) -> str:
    m = _CANONICAL_RE.search(doc)
    if not m:
        return ""
    return html_unescape(str(m.group(1) or m.group(2) or "").strip())


def _extract_page_title(doc: str) -> str:
    for pat in (_H1_RE, _OG_TITLE_RE, _TITLE_RE):
        m = pat.search(doc)
        if m:
            raw = m.group(1) if m.lastindex == 1 else (m.group(1) or m.group(2))
            txt = _clean_text(raw, max_len=200)
            if txt:
                return txt
    return ""


class _JavBangersCatalogParser(HTMLParser):
    """Stdlib HTML parser for JavBangers KVS ``div.video-item`` cards and pagination."""

    def __init__(self, *, page: int = 1) -> None:
        super().__init__(convert_charrefs=True)
        self._page = max(1, int(page or 1))
        self.cards: list[dict[str, Any]] = []
        self.has_pagination: bool = False
        self.has_next_link: bool = False
        self.has_rel_next: bool = False

        # Card state
        self._card: dict[str, Any] | None = None
        self._card_div_depth: int = 0
        self._in_inf_p: bool = False
        self._in_inf_a: bool = False
        self._capture_target: str = ""  # "duration" | "badge" | ""
        self._capture_depth: int = 0

        # Pagination state
        self._in_pagination: bool = False
        self._pag_div_depth: int = 0
        self._in_next_li: bool = False

    def _pick_preview(self, amap: dict[str, str]) -> str:
        for attr in _PREVIEW_ATTRS:
            val = amap.get(attr, "")
            if val and not val.startswith("data:"):
                return val
        return ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        amap = {k.lower(): (v or "").strip() for k, v in attrs if k}
        cls_tokens = set(amap.get("class", "").lower().split())

        if t == "link" and amap.get("rel", "").lower() == "next" and amap.get("href"):
            self.has_rel_next = True
            return

        # Pagination tracking
        if t == "div" and not self._in_pagination and "pagination" in cls_tokens:
            self.has_pagination = True
            self._in_pagination = True
            self._pag_div_depth = 1
            return
        if self._in_pagination:
            if t == "div":
                self._pag_div_depth += 1
            elif t == "li" and "next" in cls_tokens:
                self._in_next_li = True
            elif t == "a":
                href = amap.get("href", "")
                if self._in_next_li and href and not href.startswith(("#", "javascript:")):
                    self.has_next_link = True
                elif amap.get("rel", "").lower() == "next" and href:
                    self.has_next_link = True
                else:
                    params = amap.get("data-parameters", "")
                    for candidate in (params, href):
                        m_pg = _PAG_NEXT_NUM_RE.search(candidate)
                        if m_pg:
                            num = int(m_pg.group(1) or m_pg.group(2))
                            if num == self._page + 1:
                                self.has_next_link = True
            return

        # Card start
        if self._card is None:
            if t == "div" and "video-item" in cls_tokens:
                self._card = {
                    "href": "",
                    "thumb_title": "",
                    "inf_title": "",
                    "inf_text": [],
                    "img_alt": "",
                    "cover": "",
                    "preview": self._pick_preview(amap),
                    "duration": [],
                    "badge": [],
                    "fav_id": "",
                    "is_private": "private" in cls_tokens,
                }
                self._card_div_depth = 1
                self._in_inf_p = False
                self._in_inf_a = False
                self._capture_target = ""
                self._capture_depth = 0
            return

        # Inside an active video-item card
        card = self._card
        if t == "div":
            self._card_div_depth += 1
            if "ico-private" in cls_tokens or "line-private" in cls_tokens or "private" in cls_tokens:
                card["is_private"] = True
            if "durations" in cls_tokens or "duration" in cls_tokens:
                self._capture_target = "duration"
                self._capture_depth = self._card_div_depth
            elif cls_tokens & {"hd-text-icon", "quality", "is-hd"}:
                self._capture_target = "badge"
                self._capture_depth = self._card_div_depth
            return

        if t == "p" and "inf" in cls_tokens:
            self._in_inf_p = True
            return

        if t == "a":
            href = amap.get("href", "")
            title = amap.get("title", "")
            prev = self._pick_preview(amap)
            if prev and not card["preview"]:
                card["preview"] = prev
            is_video_link = bool(href) and not href.startswith(("#", "javascript:", "mailto:"))
            if is_video_link:
                if "thumb" in cls_tokens:
                    card["href"] = href
                    if title:
                        card["thumb_title"] = title
                elif self._in_inf_p:
                    if not card["href"]:
                        card["href"] = href
                    if title and not card["inf_title"]:
                        card["inf_title"] = title
                    self._in_inf_a = True
                elif "/video/" in href and not card["href"]:
                    card["href"] = href
                    if title and not card["thumb_title"]:
                        card["thumb_title"] = title
            return

        if t == "img":
            prev = self._pick_preview(amap)
            if prev and not card["preview"]:
                card["preview"] = prev
            if not card["cover"]:
                for attr in _COVER_ATTRS:
                    val = amap.get(attr, "")
                    if val and not val.startswith("data:") and "no_image" not in val.lower():
                        card["cover"] = val
                        break
            alt = amap.get("alt", "")
            if alt and not card["img_alt"]:
                card["img_alt"] = alt
            return

        if t == "span":
            fav_id = amap.get("data-fav-video-id", "")
            if fav_id.isdigit() and not card["fav_id"]:
                card["fav_id"] = fav_id
            if "ico-private" in cls_tokens or "line-private" in cls_tokens:
                card["is_private"] = True
            if not self._capture_target:
                if cls_tokens & {"duration", "durations"}:
                    self._capture_target = "duration"
                    self._capture_depth = -1
                elif cls_tokens & {"hd-text-icon", "quality", "is-hd"}:
                    self._capture_target = "badge"
                    self._capture_depth = -1

    def handle_data(self, data: str) -> None:
        if self._card is None or not data:
            return
        if self._capture_target == "duration":
            self._card["duration"].append(data)
        elif self._capture_target == "badge":
            self._card["badge"].append(data)
        elif self._in_inf_a:
            self._card["inf_text"].append(data)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if self._in_pagination:
            if t == "li":
                self._in_next_li = False
            elif t == "div":
                self._pag_div_depth -= 1
                if self._pag_div_depth <= 0:
                    self._in_pagination = False
                    self._in_next_li = False
            return

        if self._card is None:
            return

        if t == "a" and self._in_inf_a:
            self._in_inf_a = False
        elif t == "p" and self._in_inf_p:
            self._in_inf_p = False
            self._in_inf_a = False
        elif t == "span" and self._capture_depth == -1:
            self._capture_target = ""
            self._capture_depth = 0
        elif t == "div":
            if self._capture_target and self._card_div_depth == self._capture_depth:
                self._capture_target = ""
                self._capture_depth = 0
            self._card_div_depth -= 1
            if self._card_div_depth <= 0:
                self.cards.append(self._card)
                self._card = None
                self._card_div_depth = 0
                self._in_inf_p = False
                self._in_inf_a = False
                self._capture_target = ""
                self._capture_depth = 0


class JavBangersAdapter(VhubSiteAdapter):
    """JavBangers static KVS catalog & multi-quality MP4 stream adapter (Lite-safe)."""

    key: str = "javbangers"
    title: str = "JavBangers"
    mirrors: tuple[str, ...] = ("https://www.javbangers.com",)
    requires_webengine_catalog: bool = False
    requires_webengine_stream: bool = False

    def __init__(
        self,
        *,
        mirrors: tuple[str, ...] | None = None,
        timeout: float = 10.0,
        allow_loopback_for_tests: bool = False,
    ) -> None:
        if mirrors is not None:
            cleaned = tuple(str(m).strip().rstrip("/") for m in mirrors if str(m or "").strip())
            if cleaned:
                self.mirrors = cleaned
        self.timeout = float(timeout)
        self._allow_loopback_for_tests = bool(allow_loopback_for_tests)

    def categories(self) -> list[VhubCategory]:
        return list(JAVBANGERS_CATEGORIES)

    def build_list_url(self, category: str = "", page: int = 1, base: str | None = None) -> str:
        root = (base or self.active_base).rstrip("/")
        cat_raw = str(category or "").strip()
        if cat_raw in _CATEGORY_MAP:
            path = _CATEGORY_MAP[cat_raw].path_or_tid
        elif cat_raw.startswith("/"):
            path = "/" + cat_raw.strip("/") + "/"
        else:
            path = JAVBANGERS_CATEGORIES[0].path_or_tid

        pg = max(1, int(page or 1))
        if pg <= 1:
            return f"{root}{path}"
        return f"{root}{path.rstrip('/')}/{pg}/"

    def build_search_url(self, query: str, page: int = 1, base: str | None = None) -> str:
        root = (base or self.active_base).rstrip("/")
        cleaned = _WS_RE.sub(" ", str(query or "").strip())
        pg = max(1, int(page or 1))
        if not cleaned:
            return self.build_list_url(JAVBANGERS_CATEGORIES[0].key, page=pg, base=root)
        encoded = quote(cleaned, safe="")
        if pg <= 1:
            return f"{root}/search/{encoded}/"
        return f"{root}/search/{encoded}/{pg}/"

    def parse_catalog_html(self, html: str, *, base_url: str = "", page: int = 1) -> VhubCatalogPage:
        doc = str(html or "")
        pg = max(1, int(page or 1))
        root = str(base_url or self.active_base).strip() or self.active_base
        allow_lb = bool(getattr(self, "_allow_loopback_for_tests", False))

        parser = _JavBangersCatalogParser(page=pg)
        try:
            parser.feed(doc)
        except Exception:  # noqa: BLE001
            pass

        items: list[VhubVideoItem] = []
        seen_urls: set[str] = set()
        for card in parser.cards:
            if card.get("is_private"):
                continue
            raw_href = str(card.get("href") or "").strip()
            raw_cover = str(card.get("cover") or "").strip()
            if not raw_href or not raw_cover:
                continue
            full_url = normalize_relative_url(raw_href, root)
            cover_url = normalize_relative_url(raw_cover, root)
            if not full_url or not cover_url or full_url in seen_urls:
                continue
            if "albums." in cover_url.lower() or "/album/" in full_url.lower():
                continue
            if _AD_HOST_RE.search(urlsplit(full_url).hostname or ""):
                continue

            try:
                safe_url = validate_vhub_url(full_url, allow_loopback_for_tests=allow_lb)
                safe_cover = validate_vhub_url(cover_url, allow_loopback_for_tests=allow_lb)
            except ValueError:
                continue

            inf_text = _clean_text("".join(card.get("inf_text") or ()))
            title = (
                _clean_text(card.get("thumb_title"))
                or _clean_text(card.get("inf_title"))
                or _clean_text(card.get("img_alt"))
                or inf_text
                or safe_url.rstrip("/").rsplit("/", 1)[-1]
            )
            if not is_compliant_vhub_text(title):
                continue

            seen_urls.add(safe_url)

            m_id = _VIDEO_ID_PATH_RE.search(urlsplit(safe_url).path)
            video_id = (
                m_id.group(1)
                if m_id
                else (str(card.get("fav_id") or "").strip() or safe_url.rstrip("/").rsplit("/", 1)[-1])
            )

            dur_raw = _clean_text("".join(card.get("duration") or ()), max_len=24)
            m_dur = _DURATION_RE.search(dur_raw)
            duration = m_dur.group(1) if m_dur else ""

            badge = _clean_text("".join(card.get("badge") or ()), max_len=16)

            slug = urlsplit(safe_url).path.rstrip("/").rsplit("/", 1)[-1]
            code = _extract_jav_code(title) if title else _extract_jav_code(slug)

            preview_url = ""
            raw_prev = str(card.get("preview") or "").strip()
            if raw_prev:
                cand_prev = normalize_relative_url(raw_prev, root)
                if cand_prev and _is_playable_kvs_url(cand_prev):
                    try:
                        preview_url = validate_vhub_url(cand_prev, allow_loopback_for_tests=allow_lb)
                    except ValueError:
                        preview_url = ""

            cov_hdrs = tuple(self.cover_headers(safe_cover).items())
            items.append(
                VhubVideoItem(
                    site_key=self.key,
                    video_id=video_id,
                    title=title,
                    url=safe_url,
                    cover_url=safe_cover,
                    duration=duration,
                    badge=badge,
                    code=code,
                    preview_url=preview_url,
                    cover_headers=cov_hdrs,
                )
            )

        if parser.has_pagination:
            has_next = parser.has_next_link or parser.has_rel_next
        else:
            has_next = parser.has_rel_next or len(items) >= 20

        return VhubCatalogPage(
            site_key=self.key,
            items=tuple(items),
            page=pg,
            has_next=has_next,
            categories=tuple(self.categories()),
        )

    def parse_stream_html(self, html: str, item: VhubVideoItem) -> VhubStreamResult | None:
        doc = str(html or "")
        detail_ref = str(item.url or "").strip() or _extract_canonical_url(doc) or f"{self.active_base}/"

        challenge = detect_challenge_kind(doc)
        if challenge == "cloudflare":
            raise VhubChallengeError(
                f"{self.title} 需要站点验证（{challenge}）",
                url=detail_ref,
                kind=challenge,
            )

        allow_lb = bool(getattr(self, "_allow_loopback_for_tests", False))
        flashvars = parse_kvs_flashvars(doc)
        license_code = str(flashvars.get("license_code") or "").strip()

        scored: dict[str, tuple[tuple[int, int, int], VhubStreamCandidate]] = {}

        # 1. Primary KVS flashvars video_url / video_alt_url* extraction
        for key, raw_val in flashvars.items():
            m_key = _KVS_URL_KEY_RE.match(key)
            if not m_key:
                continue
            if str(flashvars.get(f"{key}_redirect") or "").strip() == "1":
                continue
            val = html_unescape(str(raw_val or "").strip())
            if not val:
                continue

            decoded = decode_kvs_url(val, license_code)
            resolved = normalize_relative_url(decoded, detail_ref)
            if not resolved or not _is_playable_kvs_url(resolved):
                continue
            try:
                safe_url = validate_vhub_url(resolved, allow_loopback_for_tests=allow_lb)
            except ValueError:
                continue

            alt_suffix = m_key.group(1)
            if key == "video_url":
                alt_rank = 0
            elif not alt_suffix:
                alt_rank = 1
            else:
                alt_rank = int(alt_suffix)

            label_hint = str(flashvars.get(f"{key}_text") or "").strip()
            is_hd_flag = str(flashvars.get(f"{key}_hd") or "").strip() in ("1", "true", "True")
            height, label, quality = _classify_kvs_quality(
                safe_url,
                label_hint,
                is_hd_flag=is_hd_flag,
                alt_rank=alt_rank,
            )
            rank_key = (height, 1 if is_hd_flag else 0, alt_rank)
            cand = VhubStreamCandidate(
                url=safe_url,
                label=label,
                quality=quality,
                is_hls=is_hls_url(safe_url),
            )
            prev = scored.get(safe_url)
            if prev is None or rank_key > prev[0]:
                scored[safe_url] = (rank_key, cand)

        # 2. Fallback: direct <video>/<source src="..."> tags if flashvars yielded nothing
        if not scored:
            for idx, m_src in enumerate(_SOURCE_TAG_RE.finditer(doc)):
                raw_src = html_unescape(m_src.group(1).strip())
                resolved = normalize_relative_url(raw_src, detail_ref)
                if not resolved or not _is_playable_kvs_url(resolved):
                    continue
                try:
                    safe_url = validate_vhub_url(resolved, allow_loopback_for_tests=allow_lb)
                except ValueError:
                    continue
                height, label, quality = _classify_kvs_quality(
                    safe_url,
                    "",
                    is_hd_flag=False,
                    alt_rank=idx,
                )
                rank_key = (height, 0, idx)
                cand = VhubStreamCandidate(
                    url=safe_url,
                    label=label,
                    quality=quality,
                    is_hls=is_hls_url(safe_url),
                )
                prev = scored.get(safe_url)
                if prev is None or rank_key > prev[0]:
                    scored[safe_url] = (rank_key, cand)

        if not scored:
            if challenge is not None:
                raise VhubChallengeError(
                    f"{self.title} 需要站点验证（{challenge}）",
                    url=detail_ref,
                    kind=challenge,
                )
            return None

        ordered = [cand for _rank, cand in sorted(scored.values(), key=lambda kv: kv[0], reverse=True)]
        primary = ordered[0]
        headers = self.stream_headers(primary.url, referer_url=detail_ref)

        title = (
            _clean_text(item.title)
            or _clean_text(flashvars.get("video_title"))
            or _extract_page_title(doc)
        )
        code = (
            str(item.code or "").strip()
            or (_extract_jav_code(title) if title else _extract_jav_code(detail_ref))
        )

        # preview_url in VhubStreamResult is reserved for video preview clips (never .jpg posters)
        preview_url = ""
        if item.preview_url and _is_playable_kvs_url(item.preview_url):
            preview_url = item.preview_url

        return VhubStreamResult(
            url=primary.url,
            headers=headers,
            is_hls=primary.is_hls,
            subtitles=(),
            preview_url=preview_url,
            candidates=tuple(ordered),
            title=title,
            code=code,
        )

    def cover_headers(self, cover_url: str) -> dict[str, str]:
        del cover_url
        return {
            "User-Agent": DEFAULT_DESKTOP_UA,
            "Accept": "image/avif,image/webp,image/*;q=0.8,*/*;q=0.8",
        }

    def stream_headers(self, stream_url: str, referer_url: str = "") -> dict[str, str]:
        """Return required playback headers (``Referer`` + ``User-Agent`` + ``Origin``).

        Live probe verified JavBangers MP4 CDN returns HTTP 403 for UA-only
        requests and HTTP 206 ``video/mp4`` when ``Referer`` is sent.
        """
        del stream_url
        ref = str(referer_url or f"{self.active_base}/").strip()
        sp = urlsplit(ref)
        if sp.scheme and sp.netloc:
            origin = f"{sp.scheme}://{sp.netloc}"
            referer = ref if (sp.path and sp.path != "/") else f"{origin}/"
        else:
            origin = self.active_base
            referer = f"{self.active_base}/"
        return {
            "User-Agent": DEFAULT_DESKTOP_UA,
            "Referer": referer,
            "Origin": origin,
        }


def create_adapter() -> JavBangersAdapter:
    """Return a default configured :class:`JavBangersAdapter` instance."""
    return JavBangersAdapter()


__all__ = [
    "JAVBANGERS_CATEGORIES",
    "JavBangersAdapter",
    "create_adapter",
    "decode_kvs_url",
    "parse_kvs_flashvars",
]
