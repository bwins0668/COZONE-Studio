"""nJAV.TV site adapter for 聚合视频 (vhub).

Static-HTML, 100% Lite-compatible adapter (zero QtWebEngine required):

* Catalog pages under ``https://njavtv.com`` (with live static failover across
  ``missav.live``, ``missav01.com``, ``missav123.com`` on ``/cn/...`` routes)
  serve server-rendered thumbnail grids with ``d.surrit.com`` cover images.
* Detail pages embed Dean Edwards ``eval(function(p,a,c,k,e,d)...)`` packed JS
  (or Surrit/Nineyu UUID template-literal / ``atob`` / ``loadSource`` scripts)
  exposing ``c.surrit.com/{uuid}/playlist.m3u8`` and quality sub-playlists.
* Live probe confirmed ``surrit.com`` HLS playlists reject UA-only requests
  with HTTP 403 and require ``Referer`` + ``Origin`` + ``User-Agent``
  (HTTP 200 ``#EXTM3U``).
"""
from __future__ import annotations

import base64
from collections.abc import Callable
from dataclasses import replace
from html import unescape as html_unescape
import re
import time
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
    _get_health_tracker,
    detect_challenge_kind,
    extract_av_code,
    is_compliant_vhub_text,
    is_direct_media_url,
    is_hls_url,
    normalize_relative_url,
    validate_vhub_url,
)
from ..vhub_resolver import (
    extract_static_streams,
    is_blocked_ad_url,
    unpack_dean_edwards,
)

DEFAULT_MIRRORS: tuple[str, ...] = ("https://njavtv.com",)
FALLBACK_MIRRORS: tuple[str, ...] = (
    "https://missav.live",
    "https://missav01.com",
    "https://missav123.com",
)
#: Ordered candidate mirror pool: live HTTP-200 ``njavtv.com`` first, verified ``/cn/...`` mirrors next.
CANDIDATE_MIRRORS: tuple[str, ...] = (
    "https://njavtv.com",
    "https://missav.live",
    "https://missav01.com",
    "https://missav123.com",
)

#: Verified categories from ``tests/fixtures/vhub/probe_manifest.json``.
CATEGORIES: tuple[VhubCategory, ...] = (
    VhubCategory(key="chinese-subtitle", label="中文字幕", path_or_tid="/dm339/cn/chinese-subtitle"),
    VhubCategory(key="new", label="最新上市", path_or_tid="/cn/new"),
    VhubCategory(key="today-hot", label="今日热门", path_or_tid="/cn/today-hot"),
    VhubCategory(key="weekly-hot", label="本周热门", path_or_tid="/cn/weekly-hot"),
)

_CATEGORY_PATHS: dict[str, str] = {
    **{cat.key: cat.path_or_tid for cat in CATEGORIES},
    **{cat.path_or_tid: cat.path_or_tid for cat in CATEGORIES},
}

_CARD_SPLIT_RE = re.compile(
    r'class=["\'][^"\']*\b(?:thumbnail|video-card|grid-item|aspect-w-16)\b',
    re.IGNORECASE,
)
_HREF_RE = re.compile(r'(?<![:\w-])href=["\']([^"\']+)["\']', re.IGNORECASE)
_IMG_TAG_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE | re.S)
_DATA_SRC_RE = re.compile(
    r'(?<![:\w-])(?:data-src|data-original|data-lazy-src)=["\']([^"\']+)["\']',
    re.IGNORECASE,
)
_SRCSET_RE = re.compile(r'(?<![:\w-])srcset=["\']([^"\']+)["\']', re.IGNORECASE)
_SRC_RE = re.compile(r'(?<![:\w-])src=["\']([^"\']+)["\']', re.IGNORECASE)
_ALT_RE = re.compile(r'(?<![:\w-])alt=["\']([^"\']*)["\']', re.IGNORECASE)
_VIDEO_PREVIEW_RE = re.compile(
    r'<video\b[^>]*?(?<![:\w-])(?:data-src|src)=["\']([^"\']+)["\']',
    re.IGNORECASE | re.S,
)
_TITLE_LINK_RE = re.compile(
    r'<a\b[^>]*\bclass=["\'][^"\']*\b(?:text-secondary|video-title|line-clamp-2)\b[^"\']*["\'][^>]*>(.*?)</a>',
    re.IGNORECASE | re.S,
)
_TITLE_HEADING_RE = re.compile(r"<h[234]\b[^>]*>(.*?)</h[234]>", re.IGNORECASE | re.S)
_DURATION_RE = re.compile(
    r"bottom-1\s+right-1[^>]*>\s*(\d{1,3}:\d{2}(?::\d{2})?)\s*</span>",
    re.IGNORECASE | re.S,
)
_DURATION_FALLBACK_RE = re.compile(
    r"<span\b[^>]*>\s*(\d{1,3}:\d{2}(?::\d{2})?)\s*</span>",
    re.IGNORECASE,
)
_BADGE_RE = re.compile(
    r"bottom-1\s+left-1[^>]*>\s*([^<]{1,16})\s*</span>",
    re.IGNORECASE | re.S,
)
_NEXT_REL_RE = re.compile(r'rel=["\']next["\']', re.IGNORECASE)
_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")

_PACKED_VAR_URL_RE = re.compile(
    r"""\b(?P<key>source(?:2160|1920|1440|1280|1080|842|720|480|360)?|hlsUrl|hls_url|videoUrl|video_url|streamUrl|m3u8Url)"""
    r"""\s*[:=]\s*(['"])(?P<val>[^'"\r\n<>]{8,2048})\2""",
    re.IGNORECASE,
)
_PACKED_QUOTED_URL_RE = re.compile(
    r"""(['"])((?:https?:(?:\\?/|\\u002[fF]){2})[^'"\r\n<>\s]{8,2048})\1""",
    re.IGNORECASE,
)
_LOAD_SOURCE_RE = re.compile(
    r"""(?:loadSource|attachSource)\s*\(\s*(['"])([^'"\r\n<>]{8,2048})\1\s*\)""",
    re.IGNORECASE,
)
_ATOB_CALL_RE = re.compile(
    r"""atob\s*\(\s*(['"])([A-Za-z0-9+/=]{16,4096})\1\s*\)""",
    re.IGNORECASE,
)
_UUID_RE = re.compile(
    r"\b([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b",
    re.IGNORECASE,
)
_SURRIT_HOST_RE = re.compile(
    r"\b((?:[a-z0-9-]+\.)?(?:surrit|nineyu)\.com)\b",
    re.IGNORECASE,
)
_PREVIEW_URL_RE = re.compile(
    r"(?:(?:^|[/_\-.])(?:preview|trailer|sample|teaser)(?:[/_\-.]|$)|preview\.mp4)",
    re.IGNORECASE,
)
_TITLE_H1_RE = re.compile(r"<h1\b[^>]*>(.*?)</h1>", re.IGNORECASE | re.S)
_OG_TITLE_RE = re.compile(
    r'<meta\b[^>]*property=["\']og:title["\'][^>]*content=["\']([^"\']+)["\']',
    re.IGNORECASE,
)
_TITLE_TAG_RE = re.compile(r"<title\b[^>]*>(.*?)</title>", re.IGNORECASE | re.S)


def _clean_text(raw: str, *, max_len: int = 180) -> str:
    txt = html_unescape(_TAG_STRIP_RE.sub("", str(raw or ""))).strip()
    return _WS_RE.sub(" ", txt)[:max_len]


def _unescape_js_url(raw: str) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    s = s.replace("\\/", "/").replace("\\u002F", "/").replace("\\u002f", "/")
    s = s.replace("\\u0026", "&").replace("\\u003d", "=").replace("\\u003D", "=")
    return html_unescape(s).strip()


def _rewrite_origin(url: str, base_mirror: str) -> str:
    sp = urlsplit(url)
    mb = urlsplit(base_mirror)
    if not mb.scheme or not mb.netloc:
        return url
    return urlunsplit((mb.scheme, mb.netloc, sp.path, sp.query, sp.fragment))


def _extract_page_title(doc: str) -> str:
    for pattern in (_TITLE_H1_RE, _OG_TITLE_RE, _TITLE_TAG_RE):
        m = pattern.search(doc)
        if m:
            txt = _clean_text(m.group(1), max_len=200)
            if txt:
                return txt
    return ""


def _classify_stream_candidate(url: str, hint: str = "") -> tuple[int, str, str]:
    low_url = url.lower()
    low_hint = f"{hint} {url}".lower()
    hls = is_hls_url(url)

    is_master = (
        hls
        and bool(re.search(r"/(?:playlist|master|index)\.m3u8(?:\?|$)", low_url))
        and not re.search(r"/(?:2160|1440|1080|720|480|360)p/", low_url)
    )
    if is_master:
        return (100, "自适应 HLS", "HD")
    if re.search(r"(?:2160p|4k|uhd)", low_hint):
        return (90 if hls else 75, "4K", "4K")
    if re.search(r"(?:1440p|2k|qhd)", low_hint):
        return (85 if hls else 70, "1440P", "1440P")
    if re.search(r"(?:1080p|fhd|source1920)", low_hint):
        return (80 if hls else 65, "1080P", "1080P")
    if re.search(r"(?:720p|source1280|source842|source720)", low_hint):
        return (70 if hls else 55, "720P", "720P")
    if re.search(r"(?:480p|source480)", low_hint):
        return (60 if hls else 45, "480P", "480P")
    if re.search(r"(?:360p|source360)", low_hint):
        return (50 if hls else 35, "360P", "360P")
    return (72 if hls else 50, "HLS 高清" if hls else "MP4 高清", "HD")


class NjavTvAdapter(VhubSiteAdapter):
    """nJAV.TV static catalog & Dean Edwards packed HLS stream adapter (Lite-safe)."""

    key: str = "njavtv"
    title: str = "nJAV.TV"
    mirrors: tuple[str, ...] = DEFAULT_MIRRORS
    fallback_mirrors: tuple[str, ...] = FALLBACK_MIRRORS
    requires_webengine_catalog: bool = False
    requires_webengine_stream: bool = False

    def __init__(
        self,
        *,
        mirrors: tuple[str, ...] | None = None,
        allow_loopback_for_tests: bool = False,
    ) -> None:
        self._allow_loopback_for_tests = bool(allow_loopback_for_tests)
        if mirrors:
            cleaned = tuple(str(m).strip().rstrip("/") for m in mirrors if str(m or "").strip())
            if cleaned:
                self.mirrors = cleaned

    def _candidate_pool(self) -> tuple[str, ...]:
        cur = tuple(str(m).strip().rstrip("/") for m in (self.mirrors or ()) if str(m or "").strip())
        if cur == DEFAULT_MIRRORS:
            return CANDIDATE_MIRRORS
        return cur

    def _ordered_mirrors(self) -> tuple[str, ...]:
        pool = self._candidate_pool()
        if len(pool) <= 1 or not self.key:
            return pool
        tracker = _get_health_tracker()
        if tracker is not None:
            try:
                ordered = tracker.ordered_mirrors(self.key, pool)
                if ordered:
                    return tuple(ordered)
            except Exception:  # noqa: BLE001
                pass
        return pool

    def _matching_mirror_base(self, url: str) -> str:
        if not url:
            return ""
        try:
            u_netloc = (urlsplit(url).netloc or "").lower()
        except ValueError:
            return ""
        if not u_netloc:
            return ""
        for mirror in self._candidate_pool():
            try:
                if (urlsplit(mirror).netloc or "").lower() == u_netloc:
                    return mirror
            except ValueError:
                continue
        return ""

    def categories(self) -> list[VhubCategory]:
        return list(CATEGORIES)

    def build_list_url(self, category: str = "", page: int = 1, base: str | None = None) -> str:
        cat = str(category or "").strip()
        path = _CATEGORY_PATHS.get(cat, CATEGORIES[0].path_or_tid)
        root = (base or self.active_base).rstrip("/")
        url = f"{root}{path}"
        pg = max(1, int(page or 1))
        if pg > 1:
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}page={pg}"
        return url

    def build_search_url(self, query: str, page: int = 1, base: str | None = None) -> str:
        pg = max(1, int(page or 1))
        q = quote(str(query or "").strip(), safe="")
        root = (base or self.active_base).rstrip("/")
        if not q:
            return self.build_list_url("new", page=pg, base=root)
        url = f"{root}/cn/search/{q}"
        if pg > 1:
            url = f"{url}?page={pg}"
        return url

    def parse_catalog_html(self, html: str, *, base_url: str = "", page: int = 1) -> VhubCatalogPage:
        doc = str(html or "")
        challenge = detect_challenge_kind(doc)
        if challenge is not None:
            raise VhubChallengeError(
                f"nJAV.TV 需要站点验证（{challenge}）",
                url=base_url or self.active_base,
                kind=challenge,
            )

        root = str(base_url or self.active_base).strip() or self.active_base
        allow_lb = bool(getattr(self, "_allow_loopback_for_tests", False))
        items: list[VhubVideoItem] = []
        seen_urls: set[str] = set()

        for chunk in _CARD_SPLIT_RE.split(doc)[1:]:
            window = chunk[:6000]
            m_href = _HREF_RE.search(window)
            if not m_href:
                continue
            raw_href = m_href.group(1).strip()
            if not raw_href or raw_href.startswith(("#", "javascript:", "mailto:")):
                continue

            full_url = normalize_relative_url(raw_href, root)
            if not full_url or is_blocked_ad_url(full_url):
                continue
            try:
                safe_url = validate_vhub_url(full_url, allow_loopback_for_tests=allow_lb)
            except ValueError:
                continue
            if safe_url in seen_urls:
                continue

            cover_url = ""
            img_alt = ""
            m_img = _IMG_TAG_RE.search(window)
            if m_img:
                img_tag = m_img.group(0)
                m_alt = _ALT_RE.search(img_tag)
                if m_alt:
                    img_alt = _clean_text(m_alt.group(1), max_len=180)
                raw_cov = ""
                m_ds = _DATA_SRC_RE.search(img_tag)
                if m_ds:
                    raw_cov = m_ds.group(1).strip()
                if not raw_cov or raw_cov.lower().startswith("data:"):
                    m_src = _SRC_RE.search(img_tag)
                    if m_src and not m_src.group(1).strip().lower().startswith("data:"):
                        raw_cov = m_src.group(1).strip()
                if not raw_cov:
                    m_ss = _SRCSET_RE.search(img_tag)
                    if m_ss:
                        raw_cov = m_ss.group(1).split(",")[0].strip().split(" ")[0]
                if raw_cov and not raw_cov.lower().startswith("data:"):
                    norm_cov = normalize_relative_url(raw_cov, root)
                    if norm_cov and not is_blocked_ad_url(norm_cov):
                        try:
                            cover_url = validate_vhub_url(norm_cov, allow_loopback_for_tests=allow_lb)
                        except ValueError:
                            cover_url = ""
            if not cover_url:
                continue

            title = ""
            m_title = _TITLE_LINK_RE.search(window) or _TITLE_HEADING_RE.search(window)
            if m_title:
                title = _clean_text(m_title.group(1), max_len=180)
            slug = urlsplit(safe_url).path.rstrip("/").rsplit("/", 1)[-1]
            if not title:
                title = img_alt or slug or safe_url

            m_dur = _DURATION_RE.search(window) or _DURATION_FALLBACK_RE.search(window)
            duration = m_dur.group(1).strip() if m_dur else ""

            m_badge = _BADGE_RE.search(window)
            badge = _clean_text(m_badge.group(1), max_len=16) if m_badge else ""

            if not is_compliant_vhub_text(title) or not is_compliant_vhub_text(badge):
                continue

            preview_url = ""
            m_prev = _VIDEO_PREVIEW_RE.search(window)
            if m_prev:
                raw_prev = m_prev.group(1).strip()
                norm_prev = normalize_relative_url(raw_prev, root)
                if norm_prev and not is_blocked_ad_url(norm_prev):
                    try:
                        preview_url = validate_vhub_url(norm_prev, allow_loopback_for_tests=allow_lb)
                    except ValueError:
                        preview_url = ""

            seen_urls.add(safe_url)
            code = extract_av_code(title) or extract_av_code(slug)
            cov_hdrs = tuple(self.cover_headers(cover_url).items())
            items.append(
                VhubVideoItem(
                    site_key=self.key,
                    video_id=slug or safe_url,
                    title=title,
                    url=safe_url,
                    cover_url=cover_url,
                    duration=duration,
                    badge=badge,
                    code=code,
                    preview_url=preview_url,
                    cover_headers=cov_hdrs,
                )
            )

        pg = max(1, int(page or 1))
        has_next = False
        if items:
            if _NEXT_REL_RE.search(doc) or f"page={pg + 1}" in doc:
                has_next = True
            elif len(items) >= 12 and 'aria-current="page"' not in doc:
                has_next = True

        return VhubCatalogPage(
            site_key=self.key,
            items=tuple(items),
            page=pg,
            has_next=has_next,
            categories=tuple(self.categories()),
        )

    def parse_stream_html(self, html: str, item: VhubVideoItem) -> VhubStreamResult | None:
        doc = str(html or "")
        challenge = detect_challenge_kind(doc)
        if challenge is not None:
            raise VhubChallengeError(
                f"nJAV.TV 需要站点验证（{challenge}）",
                url=item.url or self.active_base,
                kind=challenge,
            )

        allow_lb = bool(getattr(self, "_allow_loopback_for_tests", False))
        referer_base = item.url or f"{self.active_base}/"
        scored: dict[str, tuple[int, VhubStreamCandidate]] = {}
        preview_url = item.preview_url

        # 1. Primary path: unpack Dean Edwards packed JS (surrit.com playlist.m3u8 & sub-playlists)
        unpacked_blocks = unpack_dean_edwards(doc)
        raw_hits: list[tuple[int, str, str]] = []
        for block in unpacked_blocks:
            for m in _PACKED_VAR_URL_RE.finditer(block):
                raw_hits.append((30, m.group("key"), m.group("val")))
            for m in _LOAD_SOURCE_RE.finditer(block):
                raw_hits.append((28, "loadSource", m.group(2)))
            for m in _PACKED_QUOTED_URL_RE.finditer(block):
                raw_hits.append((20, "packed", m.group(2)))

        # Evolved inline fallbacks: atob("...") & loadSource(...)
        for blob in (*unpacked_blocks, doc):
            for m_b64 in _ATOB_CALL_RE.finditer(blob):
                try:
                    decoded = base64.b64decode(m_b64.group(2)).decode("utf-8", errors="ignore").strip()
                except Exception:  # noqa: BLE001
                    decoded = ""
                if decoded and (".m3u8" in decoded.lower() or ".mp4" in decoded.lower()):
                    raw_hits.append((24, "atob", decoded))
            for m_ls in _LOAD_SOURCE_RE.finditer(blob):
                raw_hits.append((22, "loadSource", m_ls.group(2)))

        for bonus, hint, raw_u in raw_hits:
            cleaned = _unescape_js_url(raw_u)
            if not cleaned or cleaned.startswith(("blob:", "data:", "javascript:")):
                continue
            resolved = normalize_relative_url(cleaned, referer_base)
            if not resolved or not is_direct_media_url(resolved) or is_blocked_ad_url(resolved):
                continue
            try:
                safe_url = validate_vhub_url(resolved, allow_loopback_for_tests=allow_lb)
            except ValueError:
                continue
            if _PREVIEW_URL_RE.search(safe_url):
                if not preview_url:
                    preview_url = safe_url
                continue
            base_prio, label, quality = _classify_stream_candidate(safe_url, hint)
            total_score = base_prio + bonus
            cand = VhubStreamCandidate(
                url=safe_url,
                label=label,
                quality=quality,
                is_hls=is_hls_url(safe_url),
            )
            prev = scored.get(safe_url)
            if prev is None or total_score > prev[0]:
                scored[safe_url] = (total_score, cand)

        if scored:
            ordered = tuple(cand for _score, cand in sorted(scored.values(), key=lambda kv: kv[0], reverse=True))
            primary = ordered[0]
            page_title = _extract_page_title(doc)
            final_title = item.title or page_title
            final_code = item.code or extract_av_code(final_title or item.url)
            return VhubStreamResult(
                url=primary.url,
                headers=self.stream_headers(primary.url, referer_url=referer_base),
                is_hls=primary.is_hls,
                preview_url=preview_url,
                candidates=ordered,
                title=final_title,
                code=final_code,
            )

        # 2. Fallback: generic static stream extractor (unpacked JS / <video> tags)
        fallback_headers = self.stream_headers("", referer_url=referer_base)
        result = extract_static_streams(
            doc,
            base_url=referer_base,
            default_headers=fallback_headers,
            allow_loopback_for_tests=allow_lb,
        )
        if result is not None:
            return replace(
                result,
                headers=self.stream_headers(result.url, referer_url=referer_base),
                preview_url=result.preview_url or preview_url,
                title=item.title or result.title,
                code=item.code or result.code or extract_av_code(item.title or item.url),
            )

        # 3. Template-literal Surrit/Nineyu UUID playlist fallback (`https://${host}/${uuid}/playlist.m3u8`)
        for blob in (*unpacked_blocks, doc):
            m_host = _SURRIT_HOST_RE.search(blob)
            if not m_host:
                continue
            host = m_host.group(1).lower()
            cdn_host = "c.surrit.com" if host in ("surrit.com", "d.surrit.com") else host
            for m_uuid in _UUID_RE.finditer(blob):
                cand_u = f"https://{cdn_host}/{m_uuid.group(1).lower()}/playlist.m3u8"
                try:
                    safe_u = validate_vhub_url(cand_u, allow_loopback_for_tests=allow_lb)
                except ValueError:
                    continue
                cand = VhubStreamCandidate(url=safe_u, label="自适应 HLS", quality="HD", is_hls=True)
                page_title = _extract_page_title(doc)
                final_title = item.title or page_title
                return VhubStreamResult(
                    url=safe_u,
                    headers=self.stream_headers(safe_u, referer_url=referer_base),
                    is_hls=True,
                    preview_url=preview_url,
                    candidates=(cand,),
                    title=final_title,
                    code=item.code or extract_av_code(final_title or item.url),
                )

        return None

    def resolve_stream_static(
        self,
        item: VhubVideoItem,
        *,
        session: Any = None,
        cookies: dict[str, str] | None = None,
        stop: Callable[[], bool] | None = None,
    ) -> VhubStreamResult | None:
        """Tier-1 static stream resolution with failover across verified ``/cn/...`` mirrors."""
        if item.direct_play_url:
            return super().resolve_stream_static(item, session=session, cookies=cookies, stop=stop)
        if not item.url:
            return None

        matched_base = self._matching_mirror_base(item.url)
        ordered = self._ordered_mirrors() if matched_base else ()
        if len(ordered) <= 1:
            return super().resolve_stream_static(item, session=session, cookies=cookies, stop=stop)

        tracker = _get_health_tracker() if self.key else None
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
            target_url = item.url if base == matched_base else _rewrite_origin(item.url, base)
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
                eff_item = item if base == matched_base else replace(item, url=final_url or target_url)
                resolved = self.parse_stream_html(html_text, eff_item)
                if tracker is not None and self.key:
                    if idx > 0 or item_failed:
                        tracker.record_success(self.key, base, elapsed_ms)
                    else:
                        tracker.record_success(self.key, "", elapsed_ms)
                return resolved
            except VhubChallengeError as exc:
                last_challenge = exc
                if tracker is not None and self.key and not (stop is not None and stop()):
                    tracker.record_failure(self.key, base, f"challenge:{exc.kind}")
            except Exception as exc:  # noqa: BLE001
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

    def cover_headers(self, cover_url: str) -> dict[str, str]:
        matched = self._matching_mirror_base(str(cover_url or "").strip())
        origin = (matched or self.active_base or DEFAULT_MIRRORS[0]).rstrip("/")
        return {
            "User-Agent": DEFAULT_DESKTOP_UA,
            "Accept": "image/avif,image/webp,image/*;q=0.8,*/*;q=0.8",
            "Referer": f"{origin}/",
            "Origin": origin,
        }

    def stream_headers(self, stream_url: str, referer_url: str = "") -> dict[str, str]:
        """Return headers required by surrit.com HLS CDN (Referer + Origin + UA)."""
        del stream_url
        ref = str(referer_url or "").strip()
        sp = urlsplit(ref) if ref else None
        if sp is not None and sp.scheme.lower() in ("http", "https") and sp.netloc:
            origin = f"{sp.scheme.lower()}://{sp.netloc}"
        else:
            origin = self.active_base
        return {
            "User-Agent": DEFAULT_DESKTOP_UA,
            "Referer": f"{origin}/",
            "Origin": origin,
        }


def create_adapter() -> NjavTvAdapter:
    """Factory returning a fresh :class:`NjavTvAdapter` instance."""
    return NjavTvAdapter()


__all__ = [
    "CANDIDATE_MIRRORS",
    "CATEGORIES",
    "DEFAULT_MIRRORS",
    "FALLBACK_MIRRORS",
    "NjavTvAdapter",
    "create_adapter",
]
