"""PornTrex site adapter for 聚合视频 (vhub).

100% pure-Python stdlib + :mod:`cozone.core.vhub_models` (Lite-safe, zero
``PySide6`` / ``QtWebEngine`` imports). Parses KVS catalog pages and decodes
KVS ``flashvars`` (including ``function/0/`` + ``license_code`` hash
deobfuscation) into quality-sorted 480p–4K MP4 candidates.
"""
from __future__ import annotations

from html import unescape as html_unescape
import re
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

_KVS_OBFUSCATED_PREFIX = "function/0/"
_KVS_HASH_LENGTH = 32

_CATEGORIES: tuple[VhubCategory, ...] = (
    VhubCategory(key="latest", label="最新更新", path_or_tid="/latest-updates/"),
    VhubCategory(key="top-rated", label="高分精选", path_or_tid="/top-rated/"),
    VhubCategory(key="most-popular", label="热门排行", path_or_tid="/most-popular/"),
    VhubCategory(key="4k", label="4K 超清", path_or_tid="/categories/4k-porn/"),
    VhubCategory(key="asian", label="亚洲专区", path_or_tid="/categories/asian/"),
)

_CATEGORY_PATHS: dict[str, str] = {c.key.lower(): c.path_or_tid for c in _CATEGORIES}

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")

# Card splitting & extraction patterns for PornTrex KVS list markup
_CARD_SPLIT_RE = re.compile(r'(?=<div\b[^>]+class=["\'][^"\']*\bvideo-item(?!-)[^"\']*["\'])', re.IGNORECASE)
_CARD_BOUNDARY_RE = re.compile(r'<div\b[^>]+class=["\'][^"\']*\bpagination\b|<footer\b', re.IGNORECASE)
_DATA_ITEM_ID_RE = re.compile(r'data-item-id=["\'](\d+)["\']', re.IGNORECASE)
_INF_LINK_RE = re.compile(
    r'<p\b[^>]+class=["\'][^"\']*\binf\b[^"\']*["\'][^>]*>\s*<a\b([^>]*)>(.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)
_THUMB_LINK_RE = re.compile(
    r'<a\b([^>]*\bhref=["\'][^"\']*/video/\d+[^"\']*["\'][^>]*)>',
    re.IGNORECASE,
)
_HREF_ATTR_RE = re.compile(r'\bhref=["\']([^"\']+)["\']', re.IGNORECASE)
_TITLE_ATTR_RE = re.compile(r'\btitle=["\']([^"\']+)["\']', re.IGNORECASE)
_ALT_ATTR_RE = re.compile(r'\balt=["\']([^"\']+)["\']', re.IGNORECASE)
_VIDEO_URL_ID_RE = re.compile(r"/video/(\d+)(?:/|$)", re.IGNORECASE)
_IMG_TAG_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
_COVER_CLASS_RE = re.compile(r'\bclass=["\'][^"\']*\b(?:cover|thumb)\b', re.IGNORECASE)
# Note: PornTrex sometimes omits whitespace before data-src (e.g. class="cover lazyload"data-src="...")
_IMG_DATA_SRC_RE = re.compile(
    r'(?:data-src|data-original|data-webp|data-lazy-src)=["\']([^"\']+)["\']',
    re.IGNORECASE,
)
_IMG_SRC_RE = re.compile(r'(?<![a-zA-Z0-9_-])src=["\']([^"\']+)["\']', re.IGNORECASE)
_DURATION_DIV_RE = re.compile(
    r'<(?:div|span)\b[^>]+class=["\'][^"\']*\bdurations?\b[^"\']*["\'][^>]*>(.*?)</(?:div|span)>',
    re.IGNORECASE | re.DOTALL,
)
_DURATION_VAL_RE = re.compile(r"\b(\d{1,3}:\d{2}(?::\d{2})?)\b")
_BADGE_DIV_RE = re.compile(
    r'<div\b[^>]+class=["\'][^"\']*\bhd-text-icon\b[^"\']*["\'][^>]*>(.*?)</div>',
    re.IGNORECASE | re.DOTALL,
)
_QUALITY_SPAN_RE = re.compile(
    r'<span\b[^>]+class=["\'][^"\']*\b(?:quality|is-hd)\b[^"\']*["\'][^>]*>(.*?)</span>',
    re.IGNORECASE | re.DOTALL,
)
_PREVIEW_ATTR_RE = re.compile(
    r'data-(?:video-)?(?:preview(?:-url)?|mediabook)=["\']([^"\']+)["\']',
    re.IGNORECASE,
)

# Pagination helpers
_PAGINATION_NEXT_RE = re.compile(
    r'<li\b[^>]+class=["\'][^"\']*\bnext\b[^"\']*["\'][^>]*>\s*<a\b[^>]+href=["\']([^"\']+)["\']',
    re.IGNORECASE,
)
_PAGINATION_MAX_RE = re.compile(r'data-max=["\'](\d+)["\']', re.IGNORECASE)
_PAGINATION_LINK_RE = re.compile(
    r'<a\b[^>]+aria-label=["\']pagination["\'][^>]+href=["\'][^"\']*/(\d+)/["\']',
    re.IGNORECASE,
)

# Detail flashvars & stream extraction patterns
_FLASHVARS_BLOCK_RE = re.compile(r"(?:var\s+)?flashvars\s*=\s*\{(.*?)\}\s*;", re.IGNORECASE | re.DOTALL)
_FLASHVAR_PAIR_RE = re.compile(
    r"""(?<![A-Za-z0-9_])([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(?:'((?:\\.|[^'\\])*)'|"((?:\\.|[^"\\])*)")""",
    re.DOTALL,
)
_FALLBACK_VIDEO_VAR_RE = re.compile(
    r"""\b(video_url|video_alt_url\d*)\s*[:=]\s*(['"])((?:\\.|[^'\\])*)\2""",
    re.IGNORECASE,
)
_FALLBACK_LICENSE_RE = re.compile(
    r"""\blicense_code\s*[:=]\s*(['"])((?:\\.|[^'\\])*)\1""",
    re.IGNORECASE,
)
_SOURCE_TAG_RE = re.compile(r'<source\b[^>]+src=["\']([^"\']+)["\'][^>]*>', re.IGNORECASE)
_DETAIL_TITLE_RE = re.compile(
    r'<p\b[^>]+class=["\'][^"\']*\btitle-video\b[^"\']*["\'][^>]*>(.*?)</p>',
    re.IGNORECASE | re.DOTALL,
)
_OG_TITLE_RE = re.compile(
    r'<meta\b[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']',
    re.IGNORECASE,
)
_H1_RE = re.compile(r"<h1\b[^>]*>(.*?)</h1>", re.IGNORECASE | re.DOTALL)

_NON_MEDIA_EXT_RE = re.compile(
    r"\.(?:jpe?g|png|gif|webp|avif|svg|ico|css|m?js|html?|php|json|xml|txt)$",
    re.IGNORECASE,
)
_VIDEO_PREVIEW_EXT_RE = re.compile(r"\.(?:mp4|m4v|webm|mov)(?:\?|$|/)", re.IGNORECASE)
_AD_HOST_RE = re.compile(
    r"(?:gsrv\.dev|rmzsglng\.com|exoclick|exosrv|juicyads|trafficjunky|popads|adsterra|stripchat|chaturbate|doubleclick)",
    re.IGNORECASE,
)
_GENERIC_UI_TITLES = frozenset({"add to favourites", "add to favorites", "watch later", "favorite", "favourites"})
_FLASHVAR_URL_KEY_RE = re.compile(r"^video_(?:alt_)?url(\d*)$", re.IGNORECASE)


def _clean_text(raw: str, *, max_len: int = 180) -> str:
    txt = html_unescape(_TAG_RE.sub(" ", str(raw or ""))).strip()
    txt = _WS_RE.sub(" ", txt)
    return txt[:max_len]


def _unescape_js_literal(raw: str) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    s = (
        s.replace("\\/", "/")
        .replace("\\'", "'")
        .replace('\\"', '"')
        .replace("\\u002F", "/")
        .replace("\\u002f", "/")
        .replace("\\u0026", "&")
        .replace("\\u003D", "=")
        .replace("\\u003d", "=")
    )
    return html_unescape(s).strip()


def _kvs_license_token(license_code: str) -> list[int]:
    """Compute the 32-digit KVS permutation token from ``flashvars.license_code``."""
    digits = "".join(ch for ch in str(license_code or "") if ch.isdigit())
    if len(digits) < 4:
        return []
    license_values = [int(ch) for ch in digits]
    mod_digits = digits.replace("0", "1")
    center = len(mod_digits) // 2
    front_half = int(mod_digits[: center + 1])
    back_half = int(mod_digits[center:])
    diff_str = str(4 * abs(front_half - back_half))[: center + 1]
    token: list[int] = []
    for idx, ch in enumerate(diff_str):
        cur = int(ch)
        for offset in range(4):
            pos = idx + offset
            if pos < len(license_values):
                token.append((license_values[pos] + cur) % 10)
    return token


def decode_kvs_url(video_url: str, license_code: str = "") -> str:
    """Decode a KVS ``function/0/`` obfuscated media URL using ``license_code``.

    Plain HTTP(S) URLs without the ``function/0/`` prefix are returned
    unchanged.
    """
    raw = _unescape_js_literal(video_url)
    if not raw.startswith(_KVS_OBFUSCATED_PREFIX):
        return raw

    stripped = raw[len(_KVS_OBFUSCATED_PREFIX) :]
    if stripped.startswith("//"):
        stripped = f"https:{stripped}"
    parsed = urlsplit(stripped)
    url_parts = parsed.path.split("/")
    token = _kvs_license_token(license_code)

    if len(url_parts) > 3 and len(url_parts[3]) >= _KVS_HASH_LENGTH and len(token) >= _KVS_HASH_LENGTH:
        hash_head = url_parts[3][:_KVS_HASH_LENGTH]
        hash_tail = url_parts[3][_KVS_HASH_LENGTH:]
        indices = list(range(_KVS_HASH_LENGTH))
        accum = 0
        for src in reversed(range(_KVS_HASH_LENGTH)):
            accum += token[src]
            dest = (src + accum) % _KVS_HASH_LENGTH
            indices[src], indices[dest] = indices[dest], indices[src]
        url_parts[3] = "".join(hash_head[idx] for idx in indices) + hash_tail
        return urlunsplit(parsed._replace(path="/".join(url_parts)))

    return stripped


def _classify_kvs_quality(url: str, label_hint: str = "", key_name: str = "") -> tuple[int, str, str]:
    """Return ``(rank_score, display_label, quality_code)`` for a KVS stream."""
    hint_clean = _clean_text(label_hint, max_len=32)
    combined = f"{hint_clean} {url}".lower()

    if re.search(r"(?:2160p|4k|uhd)", combined):
        return (2160, hint_clean or "4K", "4K")
    if re.search(r"(?:1440p|\b2k\b|qhd)", combined):
        return (1440, hint_clean or "1440P", "1440P")
    if re.search(r"(?:1080p|fhd)", combined):
        return (1080, hint_clean or "1080P", "1080P")
    if re.search(r"(?:720p|\bhd\b)", combined):
        return (720, hint_clean or "720P", "720P")
    if re.search(r"(?:480p|\bsd\b)", combined):
        return (480, hint_clean or "480P", "480P")
    if re.search(r"(?:360p)", combined):
        return (360, hint_clean or "360P", "360P")
    if re.search(r"(?:240p)", combined):
        return (240, hint_clean or "240P", "240P")

    # Fallback ordering by KVS alt slot number (video_alt_url2 > video_alt_url > video_url)
    m_key = _FLASHVAR_URL_KEY_RE.match(key_name or "")
    if m_key and "alt" in (key_name or "").lower():
        slot = int(m_key.group(1)) if m_key.group(1) else 1
        return (600 + slot * 50, hint_clean or "HD", "HD")
    return (500, hint_clean or "MP4 高清", "HD")


def _extract_flashvars(html: str) -> dict[str, str]:
    """Extract string key/value pairs from the KVS ``var flashvars = {...};`` block."""
    m_block = _FLASHVARS_BLOCK_RE.search(html)
    if not m_block:
        return {}
    block = m_block.group(1)
    parsed: dict[str, str] = {}
    for m_pair in _FLASHVAR_PAIR_RE.finditer(block):
        key = m_pair.group(1)
        val = m_pair.group(2) if m_pair.group(2) is not None else (m_pair.group(3) or "")
        parsed[key] = _unescape_js_literal(val)
    return parsed


def _is_playable_stream_url(url: str) -> bool:
    sp = urlsplit(url)
    if sp.scheme.lower() not in ("http", "https") or not sp.netloc:
        return False
    host = (sp.hostname or "").lower()
    if _AD_HOST_RE.search(host):
        return False
    trimmed_path = (sp.path or "").rstrip("/")
    if _NON_MEDIA_EXT_RE.search(trimmed_path):
        return False
    return is_direct_media_url(url)


def _extract_img_cover(card_html: str) -> tuple[str, str]:
    """Return ``(raw_cover_url, alt_text)`` from the primary card ``<img>``."""
    preferred: tuple[str, str] | None = None
    fallback: tuple[str, str] | None = None
    for m_img in _IMG_TAG_RE.finditer(card_html):
        tag = m_img.group(0)
        m_src = _IMG_DATA_SRC_RE.search(tag) or _IMG_SRC_RE.search(tag)
        if not m_src:
            continue
        src = html_unescape(m_src.group(1)).strip()
        if not src or src.startswith("data:") or "albums." in src.lower():
            continue
        m_alt = _ALT_ATTR_RE.search(tag)
        alt = _clean_text(m_alt.group(1)) if m_alt else ""
        if _COVER_CLASS_RE.search(tag):
            preferred = (src, alt)
            break
        if fallback is None:
            fallback = (src, alt)
    return preferred or fallback or ("", "")


def _extract_badge(card_html: str) -> str:
    m_div = _BADGE_DIV_RE.search(card_html)
    if m_div:
        return _clean_text(m_div.group(1), max_len=24)
    m_span = _QUALITY_SPAN_RE.search(card_html)
    if m_span:
        return _clean_text(m_span.group(1), max_len=24)
    return ""


class PornTrexAdapter(VhubSiteAdapter):
    """PornTrex KVS static HTML catalog & multi-quality MP4 stream adapter."""

    key: str = "porntrex"
    title: str = "PornTrex"
    mirrors: tuple[str, ...] = ("https://www.porntrex.com",)
    requires_webengine_catalog: bool = False
    requires_webengine_stream: bool = False

    def categories(self) -> list[VhubCategory]:
        return list(_CATEGORIES)

    def build_list_url(self, category: str = "", page: int = 1, base: str | None = None) -> str:
        root = (base or self.active_base).rstrip("/")
        raw_cat = str(category or "").strip()
        if not raw_cat:
            path = _CATEGORIES[0].path_or_tid
        elif raw_cat.lower() in _CATEGORY_PATHS:
            path = _CATEGORY_PATHS[raw_cat.lower()]
        elif raw_cat.startswith("/") and not raw_cat.startswith("//"):
            path = "/" + raw_cat.strip("/") + "/"
        else:
            path = _CATEGORIES[0].path_or_tid

        pg = max(1, int(page or 1))
        if pg <= 1:
            return f"{root}{path}"
        return f"{root}{path}{pg}/"

    def build_search_url(self, query: str, page: int = 1, base: str | None = None) -> str:
        raw_q = str(query or "").strip()
        pg = max(1, int(page or 1))
        if not raw_q:
            return self.build_list_url(page=pg, base=base)
        root = (base or self.active_base).rstrip("/")
        slug = quote(_WS_RE.sub("-", raw_q), safe="")
        if pg <= 1:
            return f"{root}/search/{slug}/"
        return f"{root}/search/{slug}/{pg}/"

    def parse_catalog_html(self, html: str, *, base_url: str = "", page: int = 1) -> VhubCatalogPage:
        doc = str(html or "")
        pg = max(1, int(page or 1))
        root = str(base_url or f"{self.active_base}/").strip()
        allow_lb = bool(getattr(self, "_allow_loopback_for_tests", False))

        chunks = _CARD_SPLIT_RE.split(doc)[1:]
        if not chunks:
            challenge = detect_challenge_kind(doc)
            if challenge is not None:
                raise VhubChallengeError(
                    f"PornTrex 需要站点验证（{challenge}）",
                    url=root,
                    kind=challenge,
                )
            return VhubCatalogPage(
                site_key=self.key,
                items=(),
                page=pg,
                has_next=False,
                categories=tuple(self.categories()),
            )

        items: list[VhubVideoItem] = []
        seen_ids: set[str] = set()
        seen_urls: set[str] = set()

        for raw_chunk in chunks:
            m_bound = _CARD_BOUNDARY_RE.search(raw_chunk)
            chunk = raw_chunk[: m_bound.start()] if m_bound else raw_chunk[:8000]

            raw_href = ""
            title = ""

            # Priority 1: <p class="inf"><a href="..." title="...">Real Title</a></p>
            m_inf = _INF_LINK_RE.search(chunk)
            if m_inf:
                inf_attrs, inf_inner = m_inf.group(1), m_inf.group(2)
                m_href = _HREF_ATTR_RE.search(inf_attrs)
                if m_href:
                    raw_href = html_unescape(m_href.group(1)).strip()
                title = _clean_text(inf_inner)
                if not title:
                    m_title = _TITLE_ATTR_RE.search(inf_attrs)
                    if m_title:
                        title = _clean_text(m_title.group(1))

            # Priority 2: thumbnail <a href="/video/...">
            if not raw_href:
                m_thumb = _THUMB_LINK_RE.search(chunk)
                if m_thumb:
                    attrs = m_thumb.group(1)
                    m_href = _HREF_ATTR_RE.search(attrs)
                    if m_href:
                        raw_href = html_unescape(m_href.group(1)).strip()
                    if not title:
                        m_title = _TITLE_ATTR_RE.search(attrs)
                        if m_title:
                            cand_title = _clean_text(m_title.group(1))
                            if cand_title.lower() not in _GENERIC_UI_TITLES:
                                title = cand_title

            if not raw_href:
                continue
            full_url = normalize_relative_url(raw_href, root)
            if not full_url or not _VIDEO_URL_ID_RE.search(urlsplit(full_url).path or ""):
                continue
            if _AD_HOST_RE.search(urlsplit(full_url).hostname or ""):
                continue
            try:
                safe_url = validate_vhub_url(full_url, allow_loopback_for_tests=allow_lb)
            except ValueError:
                continue

            raw_cover, img_alt = _extract_img_cover(chunk)
            if not raw_cover:
                continue
            full_cover = normalize_relative_url(raw_cover, root)
            if not full_cover or _AD_HOST_RE.search(urlsplit(full_cover).hostname or ""):
                continue
            try:
                safe_cover = validate_vhub_url(full_cover, allow_loopback_for_tests=allow_lb)
            except ValueError:
                continue

            m_data_id = _DATA_ITEM_ID_RE.search(chunk[:300])
            m_url_id = _VIDEO_URL_ID_RE.search(urlsplit(safe_url).path or "")
            video_id = (m_data_id.group(1) if m_data_id else "") or (m_url_id.group(1) if m_url_id else "")
            if not video_id:
                video_id = safe_url.rstrip("/").rsplit("/", 1)[-1]

            if video_id in seen_ids or safe_url in seen_urls:
                continue
            seen_ids.add(video_id)
            seen_urls.add(safe_url)

            if not title or title.lower() in _GENERIC_UI_TITLES:
                if img_alt and img_alt.lower() not in _GENERIC_UI_TITLES:
                    title = img_alt
                else:
                    slug_part = safe_url.rstrip("/").rsplit("/", 1)[-1]
                    title = slug_part.replace("-", " ").strip() or video_id

            duration = ""
            m_dur_div = _DURATION_DIV_RE.search(chunk)
            if m_dur_div:
                dur_clean = _clean_text(m_dur_div.group(1), max_len=32)
                m_dur = _DURATION_VAL_RE.search(dur_clean)
                if m_dur:
                    duration = m_dur.group(1)

            badge = _extract_badge(chunk)

            preview_url = ""
            m_prev = _PREVIEW_ATTR_RE.search(chunk)
            if m_prev:
                cand_prev = normalize_relative_url(m_prev.group(1), root)
                if cand_prev and _VIDEO_PREVIEW_EXT_RE.search(cand_prev) and not _AD_HOST_RE.search(cand_prev):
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
                    code=extract_av_code(title),
                    preview_url=preview_url,
                    cover_headers=cov_hdrs,
                )
            )

        has_next = self._detect_has_next(doc, page=pg, item_count=len(items))
        return VhubCatalogPage(
            site_key=self.key,
            items=tuple(items),
            page=pg,
            has_next=has_next,
            categories=tuple(self.categories()),
        )

    @staticmethod
    def _detect_has_next(doc: str, *, page: int, item_count: int) -> bool:
        if _PAGINATION_NEXT_RE.search(doc):
            return True
        m_max = _PAGINATION_MAX_RE.search(doc)
        if m_max:
            try:
                return int(m_max.group(1)) > page
            except ValueError:
                pass
        for m_pg in _PAGINATION_LINK_RE.finditer(doc):
            try:
                if int(m_pg.group(1)) > page:
                    return True
            except ValueError:
                continue
        return item_count >= 20 and f"/{page + 1}/" in doc

    def parse_stream_html(self, html: str, item: VhubVideoItem) -> VhubStreamResult | None:
        doc = str(html or "")
        referer = item.url or f"{self.active_base}/"
        challenge = detect_challenge_kind(doc)
        if challenge is not None:
            raise VhubChallengeError(
                f"PornTrex 需要站点验证（{challenge}）",
                url=referer,
                kind=challenge,
            )

        allow_lb = bool(getattr(self, "_allow_loopback_for_tests", False))
        flashvars = _extract_flashvars(doc)
        license_code = flashvars.get("license_code", "")

        raw_streams: list[tuple[str, str, str]] = []  # (key_name, raw_url, label_hint)
        if flashvars:
            for key_name, raw_val in flashvars.items():
                if not _FLASHVAR_URL_KEY_RE.match(key_name):
                    continue
                if flashvars.get(f"{key_name}_redirect") == "1":
                    continue
                if not raw_val:
                    continue
                raw_streams.append((key_name, raw_val, flashvars.get(f"{key_name}_text", "")))
        else:
            m_lic = _FALLBACK_LICENSE_RE.search(doc)
            if m_lic:
                license_code = _unescape_js_literal(m_lic.group(2))
            for m_var in _FALLBACK_VIDEO_VAR_RE.finditer(doc):
                raw_streams.append((m_var.group(1), m_var.group(3), ""))
            if not raw_streams:
                for m_src in _SOURCE_TAG_RE.finditer(doc):
                    raw_streams.append(("source", m_src.group(1), ""))

        scored: dict[str, tuple[int, VhubStreamCandidate]] = {}
        for key_name, raw_url, label_hint in raw_streams:
            decoded = decode_kvs_url(raw_url, license_code)
            if not decoded or decoded.startswith(("blob:", "data:", "javascript:")):
                continue
            resolved = normalize_relative_url(decoded, referer)
            if not resolved or not _is_playable_stream_url(resolved):
                continue
            try:
                safe_url = validate_vhub_url(resolved, allow_loopback_for_tests=allow_lb)
            except ValueError:
                continue

            rank, label, quality = _classify_kvs_quality(safe_url, label_hint, key_name)
            cand = VhubStreamCandidate(
                url=safe_url,
                label=label,
                quality=quality,
                is_hls=is_hls_url(safe_url),
            )
            prev = scored.get(safe_url)
            if prev is None or rank > prev[0]:
                scored[safe_url] = (rank, cand)

        if not scored:
            return None

        ordered = [cand for _rank, cand in sorted(scored.values(), key=lambda kv: kv[0], reverse=True)]
        primary = ordered[0]

        page_title = flashvars.get("video_title", "")
        if not page_title:
            for pat in (_DETAIL_TITLE_RE, _OG_TITLE_RE, _H1_RE):
                m_t = pat.search(doc)
                if m_t:
                    page_title = _clean_text(m_t.group(1))
                    if page_title:
                        break

        final_title = item.title or page_title
        final_code = item.code or extract_av_code(final_title or item.url)

        preview_url = item.preview_url
        if not preview_url:
            fv_preview = flashvars.get("preview_url", "")
            if fv_preview and _VIDEO_PREVIEW_EXT_RE.search(fv_preview):
                norm_prev = normalize_relative_url(fv_preview, referer)
                try:
                    preview_url = validate_vhub_url(norm_prev, allow_loopback_for_tests=allow_lb)
                except ValueError:
                    preview_url = ""

        return VhubStreamResult(
            url=primary.url,
            headers=self.stream_headers(primary.url, referer_url=referer),
            is_hls=primary.is_hls,
            subtitles=(),
            preview_url=preview_url,
            candidates=tuple(ordered),
            title=final_title,
            code=final_code,
        )

    def cover_headers(self, cover_url: str) -> dict[str, str]:
        del cover_url
        return {
            "User-Agent": DEFAULT_DESKTOP_UA,
            "Accept": "image/avif,image/webp,image/*;q=0.8,*/*;q=0.8",
        }

    def stream_headers(self, stream_url: str, referer_url: str = "") -> dict[str, str]:
        del stream_url
        ref = str(referer_url or f"{self.active_base}/").strip()
        sp = urlsplit(ref)
        origin = f"{sp.scheme}://{sp.netloc}" if sp.scheme and sp.netloc else self.active_base
        referer = ref if (sp.path and sp.path != "/") else f"{origin}/"
        return {
            "User-Agent": DEFAULT_DESKTOP_UA,
            "Referer": referer,
            "Origin": origin,
        }


def create_adapter() -> PornTrexAdapter:
    """Factory hook used by ``vhub_registry`` to instantiate :class:`PornTrexAdapter`."""
    return PornTrexAdapter()


__all__ = [
    "PornTrexAdapter",
    "create_adapter",
    "decode_kvs_url",
]
