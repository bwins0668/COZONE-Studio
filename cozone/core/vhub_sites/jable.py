"""Jable.TV site adapter for 聚合视频 (vhub).

Cloudflare passive challenge on ``jable.tv`` clears in silent ``QWebEnginePage``
(~3 s), while the official live mirror ``https://fs1.app`` serves catalog HTML,
covers, and ``mushroomtrack.com`` HLS streams over direct HTTP 200 without
Cloudflare challenge. ``requires_webengine_catalog`` and
``requires_webengine_stream`` remain ``True`` to preserve Full/Lite contracts,
while ``CANDIDATE_MIRRORS`` puts ``https://fs1.app`` first for instant Tier-1
failover and cookie-bearing fetches.

Pure Python stdlib only — zero ``bs4`` / ``lxml`` / top-level ``QtWebEngine``
imports.
"""
from __future__ import annotations

import base64
from collections.abc import Callable
from dataclasses import replace
from html import unescape as html_unescape
import json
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
from ..vhub_resolver import extract_static_streams, is_blocked_ad_url

DEFAULT_MIRRORS: tuple[str, ...] = ("https://jable.tv",)
FALLBACK_MIRRORS: tuple[str, ...] = ("https://fs1.app",)
#: Ordered candidate mirror pool: live HTTP-200 mirror ``fs1.app`` first, ``jable.tv`` second.
CANDIDATE_MIRRORS: tuple[str, ...] = (
    "https://fs1.app",
    "https://jable.tv",
)

JABLE_CATEGORIES: tuple[VhubCategory, ...] = (
    VhubCategory(key="latest-updates", label="最近更新", path_or_tid="/latest-updates/"),
    VhubCategory(key="hot", label="热门影片", path_or_tid="/hot/"),
    VhubCategory(key="new-release", label="全新上市", path_or_tid="/new-release/"),
    VhubCategory(key="chinese-subtitle", label="中文字幕", path_or_tid="/categories/chinese-subtitle/"),
)

_CATEGORY_PATH_MAP: dict[str, str] = {c.key: c.path_or_tid for c in JABLE_CATEGORIES}
_DEFAULT_CATEGORY_PATH = JABLE_CATEGORIES[0].path_or_tid

#: Executed inside a loaded Jable.TV / FS1 list or search DOM; returns a JSON
#: object ``{"items": [...], "has_next": bool}``.
JABLE_CARDS_JS = r"""
(() => {
  const out = [];
  const seen = new Set();
  for (const box of document.querySelectorAll('.video-img-box, .video-item, .thumb-block')) {
    const links = [...box.querySelectorAll('a[href]')];
    const videoA = links.find((a) => /\/(?:s\d+\/)?videos\/[^/?#]+/i.test(a.getAttribute('href') || a.href || ''));
    if (!videoA) continue;
    const rawHref = videoA.href || videoA.getAttribute('href') || '';
    const href = rawHref.replace(/\/s\d+\/videos\//i, '/videos/');
    if (!href || seen.has(href)) continue;
    try {
      const u = new URL(href, location.href);
      const h = (u.hostname || '').toLowerCase();
      const lh = (location.hostname || '').toLowerCase();
      const known = (
        h === 'jable.tv' || h.endsWith('.jable.tv')
        || h === 'fs1.app' || h.endsWith('.fs1.app')
      );
      if (lh && h && h !== lh && !h.endsWith('.' + lh) && !known) continue;
    } catch (_err) {
      continue;
    }
    const img = box.querySelector('img[data-src]') || box.querySelector('img');
    let cover = '';
    if (img) {
      const ds = (
        img.getAttribute('data-src')
        || img.getAttribute('data-original')
        || img.getAttribute('data-lazy-src')
        || img.getAttribute('data-lazy')
        || ''
      ).trim();
      const src = (img.getAttribute('src') || '').trim();
      cover = ds || (!/placeholder/i.test(src) ? src : '');
    }
    if (!cover || /^data:/i.test(cover)) continue;
    const preview = img ? (img.getAttribute('data-preview') || '').trim() : '';
    const titleEl = box.querySelector('h6.title a, h5.title a, .detail .title a, .title a');
    const title = (
      titleEl
        ? (titleEl.textContent || '')
        : (videoA.getAttribute('title') || (img ? (img.getAttribute('alt') || '') : ''))
    ).replace(/\s+/g, ' ').trim().slice(0, 200);
    let duration = '';
    let badge = '';
    const durEl = box.querySelector('.absolute-bottom-right .label, .label');
    if (durEl) {
      const dt = (durEl.textContent || '').trim();
      if (/^\d{1,2}:\d{2}(?::\d{2})?$/.test(dt)) duration = dt;
    }
    const badgeSel = '.ribbon-top-left, .ribbon, .absolute-top-left, .absolute-top-right, .badge';
    for (const el of box.querySelectorAll(badgeSel)) {
      const bt = (el.textContent || '').replace(/\s+/g, ' ').trim();
      if (bt && !/^\d{1,2}:\d{2}(?::\d{2})?$/.test(bt)) {
        badge = bt.slice(0, 12);
        break;
      }
    }
    seen.add(href);
    out.push({
      url: href,
      cover: cover,
      preview: preview,
      title: title,
      duration: duration,
      badge: badge || 'HD',
    });
  }
  const pageNums = [];
  for (const a of document.querySelectorAll('.pagination a.page-link')) {
    const dp = a.getAttribute('data-parameters') || '';
    const mp = /from:(\d+)/i.exec(dp);
    if (mp) pageNums.push(parseInt(mp[1], 10));
    const mh = /\/(\d+)\/?(?:\?|$)/.exec(a.getAttribute('href') || '');
    if (mh) pageNums.push(parseInt(mh[1], 10));
    const txt = (a.textContent || '').trim();
    if (/^\d+$/.test(txt)) pageNums.push(parseInt(txt, 10));
  }
  const activeEl = document.querySelector('.pagination .page-link.active');
  const curPage = activeEl && /^\d+$/.test((activeEl.textContent || '').trim())
    ? parseInt(activeEl.textContent.trim(), 10)
    : 1;
  const hasNext = pageNums.some((n) => n > curPage);
  return JSON.stringify({ items: out.slice(0, 120), has_next: hasNext });
})()
"""

_CARD_SPLIT_RE = re.compile(
    r"""<(?:div|article)\b[^>]*\bclass\s*=\s*["'][^"']*\b(?:video-img-box|video-item|thumb-block)\b[^"']*["'][^>]*>""",
    re.IGNORECASE,
)
_VIDEO_HREF_RE = re.compile(
    r"""href\s*=\s*(['"])([^'"]*?/(?:s\d+/)?videos/[^'"?#]+/?(?:\?[^'"]*)?)\1""",
    re.IGNORECASE,
)
_S_PREFIX_VIDEO_RE = re.compile(r"/s\d+/videos/", re.IGNORECASE)
_VIDEO_SLUG_RE = re.compile(r"/videos/([^/?#]+)", re.IGNORECASE)
_IMG_TAG_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
_ATTR_RE = re.compile(r"""([a-zA-Z0-9_:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
_TITLE_H6_RE = re.compile(
    r"""<h[456]\b[^>]*\bclass\s*=\s*["'][^"']*\btitle\b[^"']*["'][^>]*>.*?<a\b[^>]*>(.*?)</a>""",
    re.DOTALL | re.IGNORECASE,
)
_TITLE_DETAIL_RE = re.compile(
    r"""<div\b[^>]*\bclass\s*=\s*["'][^"']*\bdetail\b[^"']*["'][^>]*>.*?<a\b[^>]*>(.*?)</a>""",
    re.DOTALL | re.IGNORECASE,
)
_DURATION_BOX_RE = re.compile(
    r"""\babsolute-bottom-right\b[^>]*>.*?<span\b[^>]*>\s*(\d{1,2}:\d{2}(?::\d{2})?)\s*</span>""",
    re.DOTALL | re.IGNORECASE,
)
_DURATION_LABEL_RE = re.compile(
    r"""<span\b[^>]*\bclass\s*=\s*["'][^"']*\blabel\b[^"']*["'][^>]*>\s*(\d{1,2}:\d{2}(?::\d{2})?)\s*</span>""",
    re.IGNORECASE,
)
_DURATION_ONLY_RE = re.compile(r"^\d{1,2}:\d{2}(?::\d{2})?$")
_CARD_BADGE_RE = re.compile(
    r"""<(?:span|div)\b[^>]*\bclass\s*=\s*["'][^"']*(?:\bribbon(?:-[a-z-]+)?|\babsolute-top-(?:left|right)|\bbadge)\b[^"']*["'][^>]*>(.*?)</(?:span|div)>""",
    re.DOTALL | re.IGNORECASE,
)
_PAGINATION_UL_RE = re.compile(
    r"""<ul\b[^>]*\bclass\s*=\s*["'][^"']*\bpagination\b[^"']*["'][^>]*>(.*?)</ul>""",
    re.DOTALL | re.IGNORECASE,
)
_PAGINATION_LINK_RE = re.compile(r"<a\b[^>]*>(.*?)</a>", re.DOTALL | re.IGNORECASE)
_PAGE_FROM_RE = re.compile(r"\bfrom[:=](\d+)", re.IGNORECASE)
_PAGE_PATH_NUM_RE = re.compile(r"/(\d+)/?(?:\?|$)")

_HLS_URL_RE = re.compile(
    r"""(?:(?:var|let|const)\s+|\bwindow\.)?(?:hlsUrl|hls_url|streamUrl|m3u8Url)\s*=\s*(['"])([^'"\r\n<>]{8,2048})\1""",
    re.IGNORECASE,
)
_KVS_FLASHVARS_URL_RE = re.compile(
    r"""\b(?P<key>video_url|video_alt_url\d*|hls_url|stream_url)\s*:\s*(['"])(?P<val>[^'"\r\n<>]{8,2048})\2""",
    re.IGNORECASE,
)
_KVS_FUNC_PREFIX_RE = re.compile(r"^function/\d+/", re.IGNORECASE)
_HLS_LOAD_SOURCE_RE = re.compile(
    r"""(?:loadSource|attachSource)\s*\(\s*(['"])([^'"\r\n<>]{8,2048})\1\s*\)""",
    re.IGNORECASE,
)
_ATOB_STREAM_RE = re.compile(
    r"""atob\s*\(\s*(['"])([A-Za-z0-9+/=]{16,4096})\1\s*\)""",
    re.IGNORECASE,
)
_THUMB_VTT_RE = re.compile(r"(?:thumbvtt|sprite|storyboard)", re.IGNORECASE)
_DETAIL_H4_RE = re.compile(
    r"""<div\b[^>]*\bclass\s*=\s*["'][^"']*\binfo-header\b[^"']*["'][^>]*>.*?<h4\b[^>]*>(.*?)</h4>""",
    re.DOTALL | re.IGNORECASE,
)
_OG_TITLE_RE = re.compile(
    r"""<meta\b[^>]*property\s*=\s*["']og:title["'][^>]*content\s*=\s*["']([^"']+)["']""",
    re.IGNORECASE,
)
_TITLE_TAG_RE = re.compile(r"<title\b[^>]*>(.*?)</title>", re.DOTALL | re.IGNORECASE)
_SITE_TITLE_SUFFIX_RE = re.compile(r"\s*[-|]\s*(?:Jable\.TV|FS1\.APP).*$", re.IGNORECASE)
_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")

#: Referer-less public Jable cover CDN asserted in probe_manifest.json.
_UA_ONLY_COVER_HOSTS: frozenset[str] = frozenset({"assets-cdn.jable.tv"})


def _clean_text(raw: Any, *, max_len: int = 200) -> str:
    txt = html_unescape(_TAG_STRIP_RE.sub("", str(raw or ""))).strip()
    txt = _WS_RE.sub(" ", txt)
    return txt[:max_len]


def _unescape_js_url(raw: str) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    s = s.replace("\\/", "/").replace("\\u002F", "/").replace("\\u002f", "/")
    s = s.replace("\\u0026", "&").replace("\\u003d", "=").replace("\\u003D", "=")
    s = _KVS_FUNC_PREFIX_RE.sub("", s)
    return html_unescape(s).strip()


def _rewrite_origin(url: str, base_mirror: str) -> str:
    sp = urlsplit(url)
    mb = urlsplit(base_mirror)
    if not mb.scheme or not mb.netloc:
        return url
    return urlunsplit((mb.scheme, mb.netloc, sp.path, sp.query, sp.fragment))


def _parse_attrs(tag_html: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for m in _ATTR_RE.finditer(tag_html):
        key = m.group(1).lower()
        val = m.group(2) if m.group(2) is not None else (m.group(3) or "")
        out[key] = html_unescape(val).strip()
    return out


def _is_placeholder_image(url: str) -> bool:
    low = str(url or "").strip().lower()
    if not low or low.startswith(("data:", "javascript:", "blob:")):
        return True
    return "placeholder" in low


def _canonicalize_video_url(raw_href: str, base_url: str) -> tuple[str, str]:
    """Resolve and canonicalize a Jable video URL, returning ``(url, slug)``."""
    resolved = normalize_relative_url(raw_href, base_url)
    if not resolved:
        return "", ""
    canonical = _S_PREFIX_VIDEO_RE.sub("/videos/", resolved)
    sp = urlsplit(canonical)
    m_slug = _VIDEO_SLUG_RE.search(sp.path or "")
    if not m_slug:
        return "", ""
    slug = m_slug.group(1).strip().strip("/")
    if not slug:
        return "", ""
    return canonical, slug


def _detect_has_next_html(html: str, *, page: int, item_count: int) -> bool:
    m_ul = _PAGINATION_UL_RE.search(html)
    if not m_ul:
        return item_count >= 24
    ul_body = m_ul.group(1)
    for m_a in _PAGINATION_LINK_RE.finditer(ul_body):
        a_tag = m_a.group(0)
        a_text = _clean_text(m_a.group(1), max_len=32)
        if "disabled" in a_tag.lower():
            continue
        for m_from in _PAGE_FROM_RE.finditer(a_tag):
            if int(m_from.group(1)) > page:
                return True
        m_href = re.search(r"""href\s*=\s*(['"])([^'"]+)\1""", a_tag, re.IGNORECASE)
        if m_href:
            m_num = _PAGE_PATH_NUM_RE.search(m_href.group(2))
            if m_num and int(m_num.group(1)) > page:
                return True
        if a_text.isdigit() and int(a_text) > page:
            return True
    return False


def _extract_detail_title(html: str) -> str:
    for pat in (_OG_TITLE_RE, _DETAIL_H4_RE, _TITLE_TAG_RE):
        m = pat.search(html)
        if m:
            txt = _clean_text(m.group(1), max_len=200)
            if pat is _TITLE_TAG_RE:
                txt = _SITE_TITLE_SUFFIX_RE.sub("", txt).strip()
            if txt:
                return txt
    return ""


class JableAdapter(VhubSiteAdapter):
    """Jable.TV catalog (HTML + DOM JS) and stream (``var hlsUrl`` + Tier 2) adapter."""

    key: str = "jable"
    title: str = "Jable.TV"
    mirrors: tuple[str, ...] = DEFAULT_MIRRORS
    fallback_mirrors: tuple[str, ...] = FALLBACK_MIRRORS
    requires_webengine_catalog: bool = True
    requires_webengine_stream: bool = True

    def __init__(
        self,
        *,
        mirrors: tuple[str, ...] | None = None,
        timeout: float = 10.0,
        allow_loopback_for_tests: bool = False,
    ) -> None:
        if mirrors:
            cleaned = tuple(str(m).strip().rstrip("/") for m in mirrors if str(m or "").strip())
            if cleaned:
                self.mirrors = cleaned
        self.timeout = float(timeout)
        self._allow_loopback_for_tests = bool(allow_loopback_for_tests)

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
        return list(JABLE_CATEGORIES)

    def build_list_url(self, category: str = "", page: int = 1, base: str | None = None) -> str:
        root = str(base or self.active_base).strip().rstrip("/")
        cat = str(category or "").strip()
        path = _CATEGORY_PATH_MAP.get(cat, _DEFAULT_CATEGORY_PATH)
        clean_path = "/" + path.strip("/") + "/"
        pg = max(1, int(page or 1))
        if pg <= 1:
            return f"{root}{clean_path}"
        return f"{root}{clean_path}{pg}/"

    def build_search_url(self, query: str, page: int = 1, base: str | None = None) -> str:
        root = str(base or self.active_base).strip().rstrip("/")
        raw_q = str(query or "").strip()
        pg = max(1, int(page or 1))
        if not raw_q:
            return self.build_list_url(page=pg, base=root)
        q = quote(raw_q, safe="")
        if pg <= 1:
            return f"{root}/search/{q}/"
        return (
            f"{root}/search/{q}/"
            f"?mode=async&function=get_block&block_id=list_videos_videos_list_search_result&from={pg}"
        )

    def catalog_js(self) -> str | None:
        return JABLE_CARDS_JS

    # ------------------------------------------------------------------ catalog parsing
    def _build_item(
        self,
        *,
        raw_href: str,
        raw_cover: str,
        raw_preview: str,
        raw_title: str,
        duration: str,
        badge: str,
        root: str,
    ) -> VhubVideoItem | None:
        canonical_url, slug = _canonicalize_video_url(raw_href, root)
        if not canonical_url or not slug:
            return None
        if is_blocked_ad_url(canonical_url):
            return None
        allowed_hosts = {
            (urlsplit(m).hostname or "").lower().rstrip(".")
            for m in (*self._candidate_pool(), *self.mirrors, root)
            if m
        }
        allowed_hosts.discard("")
        link_host = (urlsplit(canonical_url).hostname or "").lower().rstrip(".")
        if allowed_hosts and link_host and not any(
            link_host == ah or link_host.endswith("." + ah) for ah in allowed_hosts
        ):
            return None

        if _is_placeholder_image(raw_cover):
            return None
        cover_url = normalize_relative_url(raw_cover, root)
        if not cover_url or _is_placeholder_image(cover_url) or is_blocked_ad_url(cover_url):
            return None

        try:
            safe_url = validate_vhub_url(canonical_url, allow_loopback_for_tests=self._allow_loopback_for_tests)
            safe_cover = validate_vhub_url(cover_url, allow_loopback_for_tests=self._allow_loopback_for_tests)
        except ValueError:
            return None

        safe_preview = ""
        if raw_preview:
            cand_preview = normalize_relative_url(raw_preview, root)
            if cand_preview and not is_blocked_ad_url(cand_preview):
                try:
                    safe_preview = validate_vhub_url(
                        cand_preview,
                        allow_loopback_for_tests=self._allow_loopback_for_tests,
                    )
                except ValueError:
                    safe_preview = ""

        title = _clean_text(raw_title, max_len=200) or slug.upper()
        clean_badge = _clean_text(badge, max_len=12) or "HD"
        if not is_compliant_vhub_text(title) or not is_compliant_vhub_text(clean_badge):
            return None
        clean_dur = str(duration or "").strip()
        if clean_dur and not _DURATION_ONLY_RE.match(clean_dur):
            clean_dur = ""
        code = extract_av_code(title) or extract_av_code(slug)
        cov_hdrs = tuple(self.cover_headers(safe_cover).items())

        return VhubVideoItem(
            site_key=self.key,
            video_id=slug,
            title=title,
            url=safe_url,
            cover_url=safe_cover,
            duration=clean_dur,
            badge=clean_badge,
            code=code,
            preview_url=safe_preview,
            cover_headers=cov_hdrs,
        )

    def parse_catalog_html(self, html: str, *, base_url: str = "", page: int = 1) -> VhubCatalogPage:
        doc = str(html or "")
        pg = max(1, int(page or 1))
        root = str(base_url or f"{self.active_base}/").strip()

        chunks = _CARD_SPLIT_RE.split(doc)
        items: list[VhubVideoItem] = []
        seen_ids: set[str] = set()

        for chunk in chunks[1:]:
            window = chunk[:6000]
            for stop_marker in ('<ul class="pagination', "<ul class='pagination", "</section>"):
                cut = window.find(stop_marker)
                if cut >= 0:
                    window = window[:cut]

            m_href = _VIDEO_HREF_RE.search(window)
            if not m_href:
                continue
            raw_href = m_href.group(2)

            m_img = _IMG_TAG_RE.search(window)
            if not m_img:
                continue
            img_attrs = _parse_attrs(m_img.group(0))
            raw_cover = (
                img_attrs.get("data-src")
                or img_attrs.get("data-original")
                or img_attrs.get("data-lazy-src")
                or img_attrs.get("data-lazy")
                or ""
            )
            if _is_placeholder_image(raw_cover):
                raw_cover = img_attrs.get("src", "")
            if _is_placeholder_image(raw_cover) and img_attrs.get("srcset"):
                raw_cover = img_attrs["srcset"].split(",")[0].strip().split(" ")[0]
            raw_preview = img_attrs.get("data-preview", "")

            m_title = _TITLE_H6_RE.search(window) or _TITLE_DETAIL_RE.search(window)
            raw_title = m_title.group(1) if m_title else img_attrs.get("alt", "")

            m_dur = _DURATION_BOX_RE.search(window) or _DURATION_LABEL_RE.search(window)
            duration = m_dur.group(1).strip() if m_dur else ""

            badge = ""
            for m_badge in _CARD_BADGE_RE.finditer(window):
                cand_badge = _clean_text(m_badge.group(1), max_len=12)
                if cand_badge and not _DURATION_ONLY_RE.match(cand_badge):
                    badge = cand_badge
                    break

            item = self._build_item(
                raw_href=raw_href,
                raw_cover=raw_cover,
                raw_preview=raw_preview,
                raw_title=raw_title,
                duration=duration,
                badge=badge,
                root=root,
            )
            if item is None or item.video_id in seen_ids:
                continue
            seen_ids.add(item.video_id)
            items.append(item)

        has_next = _detect_has_next_html(doc, page=pg, item_count=len(items)) if items else False
        return VhubCatalogPage(
            site_key=self.key,
            items=tuple(items),
            page=pg,
            has_next=has_next,
            categories=tuple(self.categories()),
        )

    def parse_catalog_js(
        self,
        payload: Any,
        *,
        base_url: str = "",
        page: int = 1,
    ) -> VhubCatalogPage | None:
        if payload is None:
            return None
        data: Any = payload
        if isinstance(payload, str):
            raw = payload.strip()
            if not raw:
                return None
            try:
                data = json.loads(raw)
            except ValueError:
                return None

        has_next_hint: bool | None = None
        rows: Any
        if isinstance(data, dict):
            rows = data.get("items")
            if "has_next" in data:
                has_next_hint = bool(data.get("has_next"))
        elif isinstance(data, list):
            rows = data
        else:
            return None

        if not isinstance(rows, list):
            return None

        pg = max(1, int(page or 1))
        root = str(base_url or f"{self.active_base}/").strip()
        items: list[VhubVideoItem] = []
        seen_ids: set[str] = set()

        for row in rows:
            if not isinstance(row, dict):
                continue
            item = self._build_item(
                raw_href=str(row.get("url") or "").strip(),
                raw_cover=str(row.get("cover") or row.get("cover_url") or "").strip(),
                raw_preview=str(row.get("preview") or row.get("preview_url") or "").strip(),
                raw_title=str(row.get("title") or "").strip(),
                duration=str(row.get("duration") or "").strip(),
                badge=str(row.get("badge") or "").strip(),
                root=root,
            )
            if item is None or item.video_id in seen_ids:
                continue
            seen_ids.add(item.video_id)
            items.append(item)

        if not items:
            return None

        has_next = has_next_hint if has_next_hint is not None else (len(items) >= 24)
        return VhubCatalogPage(
            site_key=self.key,
            items=tuple(items),
            page=pg,
            has_next=has_next,
            categories=tuple(self.categories()),
        )

    # ------------------------------------------------------------------ stream parsing
    def parse_stream_html(self, html: str, item: VhubVideoItem) -> VhubStreamResult | None:
        doc = str(html or "")
        challenge = detect_challenge_kind(doc)
        if challenge is not None:
            raise VhubChallengeError(
                f"Jable.TV 需要站点验证（{challenge}）",
                url=item.url or self.active_base,
                kind=challenge,
            )

        referer = str(item.url or f"{self.active_base}/").strip()
        candidates: list[VhubStreamCandidate] = []
        seen_urls: set[str] = set()

        def _append_candidate(raw_stream_url: str, *, quality_hint: str = "") -> None:
            cleaned = _unescape_js_url(raw_stream_url)
            if not cleaned or _THUMB_VTT_RE.search(cleaned):
                return
            resolved = normalize_relative_url(cleaned, referer)
            if not resolved or not is_direct_media_url(resolved) or is_blocked_ad_url(resolved):
                return
            try:
                safe_url = validate_vhub_url(resolved, allow_loopback_for_tests=self._allow_loopback_for_tests)
            except ValueError:
                return
            if safe_url in seen_urls:
                return
            seen_urls.add(safe_url)
            hls = is_hls_url(safe_url)
            q_code = "1080P" if "1080" in quality_hint else ("720P" if "720" in quality_hint else "HD")
            label = "HLS 高清" if hls else (f"{q_code} MP4" if q_code != "HD" else "MP4 高清")
            candidates.append(
                VhubStreamCandidate(
                    url=safe_url,
                    label=label,
                    quality=q_code,
                    is_hls=hls,
                )
            )

        # 1. Explicit Jable `var hlsUrl = 'https://*.mushroomtrack.com/hls/.../*.m3u8'`
        for m in _HLS_URL_RE.finditer(doc):
            _append_candidate(m.group(2))

        # 2. Evolved KVS flashvars (`video_url` / `video_alt_url` / `hls_url`) & hls.loadSource(...)
        for m_kvs in _KVS_FLASHVARS_URL_RE.finditer(doc):
            _append_candidate(m_kvs.group("val"), quality_hint=m_kvs.group("key"))
        for m_ls in _HLS_LOAD_SOURCE_RE.finditer(doc):
            _append_candidate(m_ls.group(2))
        for m_b64 in _ATOB_STREAM_RE.finditer(doc):
            try:
                decoded = base64.b64decode(m_b64.group(2)).decode("utf-8", errors="ignore").strip()
            except Exception:  # noqa: BLE001
                decoded = ""
            if decoded and (".m3u8" in decoded.lower() or ".mp4" in decoded.lower()):
                _append_candidate(decoded)

        # 3. Generic static fallback (<video src>, <source>, <track> subtitles, etc.)
        static_res = extract_static_streams(
            doc,
            base_url=referer,
            default_headers=self.stream_headers("", referer_url=referer),
            allow_loopback_for_tests=self._allow_loopback_for_tests,
        )
        if static_res is not None:
            for cand in static_res.candidates:
                if cand.url in seen_urls or _THUMB_VTT_RE.search(cand.url):
                    continue
                seen_urls.add(cand.url)
                candidates.append(cand)

        if not candidates:
            return None

        primary = candidates[0]
        title = item.title or _extract_detail_title(doc) or (static_res.title if static_res else "")
        code = (
            item.code
            or extract_av_code(title)
            or (static_res.code if static_res else "")
            or extract_av_code(item.url)
        )
        preview_url = item.preview_url or (static_res.preview_url if static_res else "")
        subtitles = static_res.subtitles if static_res is not None else ()

        return VhubStreamResult(
            url=primary.url,
            headers=self.stream_headers(primary.url, referer_url=referer),
            is_hls=primary.is_hls,
            subtitles=subtitles,
            preview_url=preview_url,
            candidates=tuple(candidates),
            title=title,
            code=code,
        )

    def resolve_stream_static(
        self,
        item: VhubVideoItem,
        *,
        session: Any = None,
        cookies: dict[str, str] | None = None,
        stop: Callable[[], bool] | None = None,
    ) -> VhubStreamResult | None:
        """Tier-1 static stream resolution with automatic failover to ``fs1.app``."""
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

    # ------------------------------------------------------------------ verified headers
    def cover_headers(self, cover_url: str) -> dict[str, str]:
        base_hdrs = {
            "User-Agent": DEFAULT_DESKTOP_UA,
            "Accept": "image/avif,image/webp,image/*;q=0.8,*/*;q=0.8",
        }
        raw = str(cover_url or "").strip()
        host = (urlsplit(raw).hostname or "").lower().rstrip(".") if raw else ""
        if not host or host in _UA_ONLY_COVER_HOSTS:
            return base_hdrs
        if host == "fs1.app" or host.endswith(".fs1.app"):
            origin = "https://fs1.app"
        else:
            origin = (self._matching_mirror_base(raw) or self.active_base or DEFAULT_MIRRORS[0]).rstrip("/")
        return {
            **base_hdrs,
            "Referer": f"{origin}/",
            "Origin": origin,
        }

    def stream_headers(self, stream_url: str, referer_url: str = "") -> dict[str, str]:
        del stream_url, referer_url
        return {
            "User-Agent": DEFAULT_DESKTOP_UA,
        }


def create_adapter() -> JableAdapter:
    """Factory function for registering :class:`JableAdapter` in ``vhub_registry``."""
    return JableAdapter()


__all__ = [
    "CANDIDATE_MIRRORS",
    "DEFAULT_MIRRORS",
    "FALLBACK_MIRRORS",
    "JABLE_CARDS_JS",
    "JABLE_CATEGORIES",
    "JableAdapter",
    "create_adapter",
]
