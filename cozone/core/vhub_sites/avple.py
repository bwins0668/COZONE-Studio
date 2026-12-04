"""Avple.TV site adapter for 聚合视频 (vhub).

Avple.TV is a Next.js SSR/SPA video portal whose primary domain ``avple.tv`` sits
behind Cloudflare (cleared in silent ``QWebEnginePage``), while its official live
mirror ``https://avple.app`` serves catalog SSR HTML & ``__NEXT_DATA__`` over
direct HTTP 200 without Cloudflare challenge:

* Catalog pages (homepage ``/``, tag listings ``/tags/{tid}/{page}/date``,
  daily trends ``/trend/daily/{page}``, and search ``/search?key={q}&page={p}``)
  render ``<li>`` / card tiles AND embed structured ``__NEXT_DATA__`` JSON (or
  App Router RSC ``__next_f.push`` payloads).
* Cover images on ``asserts.avple.tv`` (320x180 WebP) return HTTP 200 with
  desktop ``User-Agent`` only, while mirror/partner image hosts receive crisp
  ``Referer`` + ``Origin`` headers.
* Detail pages embed ``props.pageProps.instance`` in ``__NEXT_DATA__`` with a
  relative CDN path (e.g. ``"hls/<id>/playlist.m3u8"`` + ``play_source_type``)
  whose actual ``*.cdnedge.live`` host is resolved by client-side JS and
  captured by Tier-2 WebEngine interception (HTTP 200 ``#EXTM3U``, UA-only).
  :meth:`AvpleAdapter.parse_stream_html` extracts absolute stream URLs (or
  explicit ``cdn_host`` + ``play`` pairs and inline player configs) when
  statically present, while deliberately ignoring bare relative ``play`` paths
  so Tier-2 sniffing resolves the genuine CDN playlist.

Pure Python stdlib only — zero ``bs4``/``lxml`` and zero top-level
``QtWebEngine`` imports.
"""
from __future__ import annotations

import base64
from collections.abc import Callable
from dataclasses import replace
from html import unescape as html_unescape
from html.parser import HTMLParser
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

DEFAULT_BASE = "https://avple.tv"
FALLBACK_MIRRORS: tuple[str, ...] = ("https://avple.app",)
#: Ordered candidate mirror pool: live HTTP-200 mirror ``avple.app`` first, ``avple.tv`` second.
CANDIDATE_MIRRORS: tuple[str, ...] = (
    "https://avple.app",
    "https://avple.tv",
)

#: Clean mainstream Avple.TV categories confirmed from live HTML & probe manifest.
CATEGORIES: tuple[tuple[str, str, str], ...] = (
    ("home", "首页精选", "/"),
    ("latest", "最新更新", "/tags/139/1/date"),
    ("trend", "近期热门", "/trend/daily/1"),
    ("madou", "麻豆传媒", "/tags/121/1/date"),
    ("hot", "热门影片", "/tags/140/1/date"),
    ("taiwan", "台湾精选", "/tags/138/1/date"),
    ("domestic", "国产专区", "/tags/142/1/date"),
    ("fc2ppv", "FC2PPV", "/tags/135/1/date"),
    ("swag", "SWAG", "/tags/122/1/date"),
)

#: Backwards-compatible category aliases (e.g. probe_manifest.json keys).
_CATEGORY_ALIASES: dict[str, str] = {
    "all": "/",
    "chinese-sub": "/tags/121/1/default",
}

_NEXT_DATA_SCRIPT_RE = re.compile(
    r"""<script\b[^>]*\bid=["']__NEXT_DATA__["'][^>]*>(.*?)</script>""",
    re.DOTALL | re.IGNORECASE,
)
_NEXT_RSC_PUSH_RE = re.compile(
    r"""self\.__next_f\.push\(\[\s*\d+\s*,\s*("(?:\\.|[^"\\])*")\s*\]\)""",
    re.DOTALL,
)
_RSC_ROW_OBJ_RE = re.compile(
    r"""\{"_id"\s*:\s*"(?P<id>\d+)"[^{}]{0,1200}?\}""",
    re.DOTALL,
)
_VIDEO_PATH_RE = re.compile(r"/video/(\d+)(?:[/?#]|$)")
_DURATION_RE = re.compile(r"^\d{1,3}:\d{2}(?::\d{2})?$")
_TAG_ROUTE_RE = re.compile(r"^/tags/(\d+)/\d+/([A-Za-z0-9_-]+)/?$")
_TREND_ROUTE_RE = re.compile(r"^/trend/([A-Za-z0-9_-]+)/\d+/?$")
_LOGO_OR_ICON_RE = re.compile(r"(?:logo\.png|favicon|avatar|sprite|banner)", re.IGNORECASE)
_HEX_HASH_RE = re.compile(r"^[0-9a-f]{12,}$", re.IGNORECASE)
_PREVIEW_MEDIA_RE = re.compile(
    r"(?:(?:^|[/_\-.])(?:preview|trailer|sample|teaser)(?:[/_\-.]|$)|preview\.mp4)",
    re.IGNORECASE,
)
_NEXT_PAGE_LINK_RE = re.compile(r'rel=["\']next["\']', re.IGNORECASE)
_ATOB_STREAM_RE = re.compile(
    r"""atob\s*\(\s*(['"])([A-Za-z0-9+/=]{16,4096})\1\s*\)""",
    re.IGNORECASE,
)
_PLAYER_CFG_URL_RE = re.compile(
    r"""(?:Artplayer|DPlayer|jwplayer)[^{]{0,120}\{[^{}]{0,600}?\b(?:url|file|src)\s*:\s*(['"])(https?:[^'"\r\n<>]+\.(?:m3u8|mp4)[^'"\r\n<>]*)\1""",
    re.IGNORECASE | re.DOTALL,
)
_WS_RE = re.compile(r"\s+")

#: Referer-less public Avple cover CDN asserted in probe_manifest.json.
_UA_ONLY_COVER_HOSTS: frozenset[str] = frozenset({"asserts.avple.tv"})

#: Priority short tags promoted to card badge when present.
_PREFERRED_BADGES: tuple[str, ...] = (
    "4K",
    "中文字幕",
    "無碼",
    "无码",
    "FC2PPV",
    "SWAG",
    "麻豆傳媒",
    "麻豆传媒",
    "國產AV",
    "国产AV",
    "台灣",
    "台湾",
    "國產自拍",
    "Cosplay",
    "HD",
)

#: Executed in the hidden Tier-2 QWebEnginePage to extract live Avple DOM cards.
CARDS_JS = r"""
(() => {
  try {
    const nextById = {};
    let nextPage = 0;
    let totalPage = 0;
    let isHome = location.pathname === '/' || location.pathname === '/home';
    const ndEl = document.getElementById('__NEXT_DATA__');
    if (ndEl && ndEl.textContent) {
      try {
        const nd = JSON.parse(ndEl.textContent);
        const pp = (nd && nd.props && nd.props.pageProps) || {};
        nextPage = Number(pp.page || 0) || 0;
        totalPage = Number(pp.totalPage || 0) || 0;
        if (nd && nd.page === '/') isHome = true;
        const collect = (rows) => {
          if (!Array.isArray(rows)) return;
          for (const row of rows) {
            if (row && row._id) nextById[String(row._id)] = row;
          }
        };
        for (const key of ['data', 'list', 'videos', 'items', 'rows', 'results']) {
          if (Array.isArray(pp[key])) collect(pp[key]);
        }
        if (pp.indexListObj && typeof pp.indexListObj === 'object') {
          for (const k of Object.keys(pp.indexListObj)) collect(pp.indexListObj[k]);
        }
      } catch (_e) {}
    }

    const out = [];
    const seen = new Set();
    const containers = [...document.querySelectorAll('li, article, .video-card')].filter(
      (el) => el.querySelector('a[href*="/video/"]')
    );
    const nodes = containers.length ? containers : [...document.querySelectorAll('a[href*="/video/"]')];

    for (const node of nodes) {
      const a = node.matches('a[href*="/video/"]') ? node : node.querySelector('a[href*="/video/"]');
      if (!a) continue;
      const href = a.href || a.getAttribute('href') || '';
      const m = /\/video\/(\d+)/.exec(href);
      if (!m) continue;
      const vid = m[1];
      if (seen.has(vid)) continue;
      seen.add(vid);

      const meta = nextById[vid] || {};
      const img = node.querySelector('img');
      let cover = img ? (img.getAttribute('data-src') || img.getAttribute('src') || '') : '';
      if (!cover || cover.startsWith('data:') || /logo\.png|favicon/i.test(cover)) {
        cover = String(meta.img_preview || meta.img_normal || '');
      }
      const h2 = node.querySelector('h2, h3');
      const title = (
        (h2 && h2.textContent) ||
        (img && img.getAttribute('alt')) ||
        meta.title ||
        ''
      ).trim().slice(0, 180);

      let duration = '';
      for (const el of node.querySelectorAll('div, span')) {
        if (el.children.length > 0) continue;
        const t = (el.textContent || '').trim();
        if (/^\d{1,3}:\d{2}(:\d{2})?$/.test(t)) {
          duration = t;
          break;
        }
      }
      if (!duration) {
        const rawDur = meta.timeLengh || meta.timeLength || meta.duration || '';
        if (rawDur) duration = String(rawDur).trim();
      }

      const tags = [];
      for (const ta of node.querySelectorAll('a[href*="/search?key="]')) {
        const t = (ta.getAttribute('title') || ta.textContent || '').replace(/^#+\s*/, '').trim();
        if (t && !tags.includes(t)) tags.push(t);
      }
      if (!tags.length && Array.isArray(meta.tags)) {
        for (const t of meta.tags) {
          const s = String(t || '').trim();
          if (s && !tags.includes(s)) tags.push(s);
        }
      }

      if (!cover) continue;
      out.push({
        id: vid,
        url: href,
        cover: cover,
        title: title,
        duration: duration,
        tags: tags.slice(0, 8),
        code: meta.code ? String(meta.code) : '',
      });
      if (out.length >= 120) break;
    }

    const hasNext = Boolean(
      (totalPage > 0 && nextPage > 0 && nextPage < totalPage) ||
      document.querySelector('a[rel="next"]') ||
      (isHome && out.length >= 10)
    );
    return JSON.stringify({
      items: out,
      page: nextPage || 1,
      total_page: totalPage,
      has_next: hasNext,
    });
  } catch (_err) {
    return JSON.stringify({ items: [], has_next: false });
  }
})()
"""


def _clean_text(value: Any, *, max_len: int = 180) -> str:
    txt = html_unescape(str(value or "")).strip()
    txt = _WS_RE.sub(" ", txt)
    return txt[:max_len]


def _rewrite_origin(url: str, base_mirror: str) -> str:
    sp = urlsplit(url)
    mb = urlsplit(base_mirror)
    if not mb.scheme or not mb.netloc:
        return url
    return urlunsplit((mb.scheme, mb.netloc, sp.path, sp.query, sp.fragment))


def _normalize_duration(value: Any) -> str:
    raw = _clean_text(value, max_len=16)
    if raw and _DURATION_RE.match(raw):
        return raw
    return ""


def _parse_next_data(html: str) -> dict[str, Any]:
    """Extract and decode ``<script id="__NEXT_DATA__">`` JSON if present."""
    m = _NEXT_DATA_SCRIPT_RE.search(str(html or ""))
    if not m:
        return {}
    try:
        parsed = json.loads(m.group(1))
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _iter_next_data_rows(next_data: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect ordered catalog item dicts from ``pageProps`` arrays or ``indexListObj``."""
    page_props = next_data.get("props", {}).get("pageProps") if isinstance(next_data.get("props"), dict) else None
    if not isinstance(page_props, dict):
        return []
    rows: list[dict[str, Any]] = []
    for list_key in ("data", "list", "videos", "items", "rows", "results"):
        data_val = page_props.get(list_key)
        if isinstance(data_val, list):
            for row in data_val:
                if isinstance(row, dict) and (row.get("_id") or row.get("id")):
                    rows.append(row)
    idx_obj = page_props.get("indexListObj")
    if isinstance(idx_obj, dict):
        for val in idx_obj.values():
            if isinstance(val, list):
                for row in val:
                    if isinstance(row, dict) and (row.get("_id") or row.get("id")):
                        rows.append(row)
    return rows


def _iter_rsc_fallback_rows(html: str) -> list[dict[str, Any]]:
    """Extract video item dicts from Next.js App Router ``self.__next_f.push`` flight chunks."""
    if "__next_f" not in html:
        return []
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for m_push in _NEXT_RSC_PUSH_RE.finditer(html):
        try:
            chunk = json.loads(m_push.group(1))
        except ValueError:
            continue
        if not isinstance(chunk, str):
            continue
        for m_row in _RSC_ROW_OBJ_RE.finditer(chunk):
            try:
                obj = json.loads(m_row.group(0))
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            rid = str(obj.get("_id") or "").strip()
            if rid and rid not in seen and (obj.get("img_preview") or obj.get("img_normal") or obj.get("cover")):
                seen.add(rid)
                rows.append(obj)
    return rows


def _select_badge(tags: list[str], *, code: str = "", raw_badge: str = "") -> str:
    """Pick a concise, readable card badge from Avple tags or default to ``HD``."""
    cleaned_raw = _clean_text(raw_badge, max_len=12).lstrip("#").strip()
    if cleaned_raw:
        return cleaned_raw

    cleaned_tags: list[str] = []
    for raw in tags:
        t = _clean_text(raw, max_len=40).lstrip("#").strip()
        if not t:
            continue
        if "/" in t:
            t = t.split("/", 1)[0].strip()
        if t and t not in cleaned_tags:
            cleaned_tags.append(t)

    for pref in _PREFERRED_BADGES:
        pref_low = pref.lower()
        for t in cleaned_tags:
            if t.lower() == pref_low:
                return t[:12]

    code_low = code.lower()
    for t in cleaned_tags:
        if len(t) > 10:
            continue
        if code_low and t.lower() == code_low:
            continue
        if _HEX_HASH_RE.match(t):
            continue
        return t
    return "HD"


def _resolve_av_code(raw_code: Any, title: str) -> str:
    """Extract a canonical AV code, ignoring numeric placeholders like ``'10'``."""
    candidate = extract_av_code(str(raw_code or ""))
    if candidate:
        return candidate
    return extract_av_code(title)


def extract_detail_metadata(html: str) -> dict[str, Any]:
    """Parse ``__NEXT_DATA__`` ``props.pageProps.instance`` from an Avple detail page.

    Returns a normalized dict (empty dict when no detail instance is embedded).
    """
    nd = _parse_next_data(html)
    props = nd.get("props") if isinstance(nd.get("props"), dict) else {}
    page_props = props.get("pageProps") if isinstance(props.get("pageProps"), dict) else {}
    inst = page_props.get("instance")
    if not isinstance(inst, dict):
        return {}

    vid = str(inst.get("_id") or inst.get("id") or "").strip()
    title = _clean_text(inst.get("title") or "")
    raw_tags = inst.get("tags") if isinstance(inst.get("tags"), list) else []
    tags = [_clean_text(t, max_len=60) for t in raw_tags if _clean_text(t, max_len=60)]
    cover_url = str(inst.get("img_normal") or inst.get("img_preview") or inst.get("cover") or "").strip()
    duration = _normalize_duration(inst.get("timeLengh") or inst.get("timeLength") or inst.get("duration") or "")
    play = str(
        inst.get("play")
        or inst.get("play_url")
        or inst.get("hls_url")
        or inst.get("m3u8_url")
        or inst.get("stream_url")
        or ""
    ).strip()
    cdn_host = str(inst.get("cdn_host") or inst.get("play_host") or "").strip()
    play_source_type = inst.get("play_source_type")
    code = _resolve_av_code(inst.get("code"), title)
    out: dict[str, Any] = {
        "video_id": vid,
        "title": title,
        "cover_url": cover_url,
        "duration": duration,
        "tags": tags,
        "code": code,
        "play": play,
        "play_source_type": play_source_type,
    }
    if cdn_host:
        out["cdn_host"] = cdn_host
    return out


class _AvpleCatalogHTMLParser(HTMLParser):
    """Stdlib HTMLParser extracting Avple ``<li>`` / ``<article>`` video card tiles in DOM order."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.cards: list[dict[str, Any]] = []
        self._container_tag = ""
        self._container_depth = 0
        self._cur: dict[str, Any] | None = None
        self._in_heading = False
        self._heading_buf: list[str] = []
        self._in_tag_link = False
        self._tag_buf: list[str] = []
        self._in_leaf_text = False
        self._leaf_buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        amap = {k.lower(): (v or "").strip() for k, v in attrs if k}
        classes = set(amap.get("class", "").lower().split())

        is_card_root = t in ("li", "article") or (t == "div" and bool(classes & {"video-card", "card-item"}))
        if is_card_root:
            if self._container_depth == 0:
                self._container_tag = t
                self._container_depth = 1
                self._cur = {
                    "id": "",
                    "url": "",
                    "cover": "",
                    "alt": "",
                    "title": "",
                    "duration": "",
                    "tags": [],
                }
                return
            if t == self._container_tag:
                self._container_depth += 1
                return

        if self._cur is None:
            return

        if t == "a":
            href = amap.get("href", "")
            if href:
                m_vid = _VIDEO_PATH_RE.search(href)
                if m_vid and not self._cur["id"]:
                    self._cur["id"] = m_vid.group(1)
                    self._cur["url"] = href
                elif "/search?key=" in href:
                    tag_title = _clean_text(amap.get("title", ""), max_len=40).lstrip("#").strip()
                    if tag_title and tag_title not in self._cur["tags"]:
                        self._cur["tags"].append(tag_title)
                    else:
                        self._in_tag_link = True
                        self._tag_buf = []
        elif t == "img" and not self._cur["cover"]:
            src = amap.get("data-src") or amap.get("data-original") or amap.get("data-lazy-src") or amap.get("src") or ""
            if src and not src.startswith("data:") and not _LOGO_OR_ICON_RE.search(src):
                self._cur["cover"] = src
                self._cur["alt"] = amap.get("alt", "")
        elif t in ("h2", "h3", "h4") and not self._cur["title"]:
            self._in_heading = True
            self._heading_buf = []
        elif t in ("div", "span") and not self._cur["duration"]:
            if self._in_leaf_text and self._leaf_buf:
                prev_txt = _clean_text("".join(self._leaf_buf), max_len=24)
                if prev_txt and _DURATION_RE.match(prev_txt):
                    self._cur["duration"] = prev_txt
            self._in_leaf_text = not bool(self._cur["duration"])
            self._leaf_buf = []

    def handle_data(self, data: str) -> None:
        if self._cur is None or not data:
            return
        if self._in_heading:
            self._heading_buf.append(data)
        if self._in_tag_link:
            self._tag_buf.append(data)
        if self._in_leaf_text:
            self._leaf_buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if self._container_depth > 0 and t == self._container_tag:
            self._container_depth -= 1
            if self._container_depth == 0 and self._cur is not None:
                if self._cur["id"] and self._cur["url"]:
                    self.cards.append(self._cur)
                self._cur = None
                self._container_tag = ""
                self._in_heading = False
                self._in_tag_link = False
                self._in_leaf_text = False
            return

        if self._cur is None:
            return

        if t in ("h2", "h3", "h4") and self._in_heading:
            self._in_heading = False
            txt = _clean_text("".join(self._heading_buf))
            if txt and not self._cur["title"]:
                self._cur["title"] = txt
            self._heading_buf = []
        elif t == "a" and self._in_tag_link:
            self._in_tag_link = False
            txt = _clean_text("".join(self._tag_buf), max_len=40).lstrip("#").strip()
            if txt and txt not in self._cur["tags"]:
                self._cur["tags"].append(txt)
            self._tag_buf = []
        elif t in ("div", "span") and self._in_leaf_text:
            self._in_leaf_text = False
            txt = _clean_text("".join(self._leaf_buf), max_len=24)
            if txt and _DURATION_RE.match(txt) and not self._cur["duration"]:
                self._cur["duration"] = txt
            self._leaf_buf = []


class AvpleAdapter(VhubSiteAdapter):
    """Avple.TV catalog & WebEngine-assisted stream adapter."""

    key: str = "avple"
    title: str = "Avple.TV"
    mirrors: tuple[str, ...] = (DEFAULT_BASE,)
    fallback_mirrors: tuple[str, ...] = FALLBACK_MIRRORS
    requires_webengine_catalog: bool = True
    requires_webengine_stream: bool = True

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
        if cur == (DEFAULT_BASE,):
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
        return [VhubCategory(key=k, label=label, path_or_tid=path) for k, label, path in CATEGORIES]

    def build_list_url(self, category: str = "", page: int = 1, base: str | None = None) -> str:
        root = (base or self.active_base).rstrip("/")
        pg = max(1, int(page or 1))
        cat = str(category or "").strip()

        cat_map = {k: path for k, _, path in CATEGORIES}
        if cat in cat_map:
            template = cat_map[cat]
        elif cat in _CATEGORY_ALIASES:
            template = _CATEGORY_ALIASES[cat]
        elif cat.startswith(("/tags/", "/trend/")):
            template = cat
        else:
            template = "/"

        if template == "/":
            if pg <= 1:
                return f"{root}/"
            return f"{root}/tags/139/{pg}/date"

        m_tag = _TAG_ROUTE_RE.match(template)
        if m_tag:
            tid, sort_key = m_tag.group(1), m_tag.group(2)
            return f"{root}/tags/{tid}/{pg}/{sort_key}"

        m_trend = _TREND_ROUTE_RE.match(template)
        if m_trend:
            period = m_trend.group(1)
            return f"{root}/trend/{period}/{pg}"

        return f"{root}/{template.lstrip('/')}"

    def build_search_url(self, query: str, page: int = 1, base: str | None = None) -> str:
        root = (base or self.active_base).rstrip("/")
        pg = max(1, int(page or 1))
        q = str(query or "").strip()
        if not q:
            return self.build_list_url("home", page=pg, base=root)
        return f"{root}/search?key={quote(q, safe='')}&page={pg}"

    def catalog_js(self) -> str | None:
        return CARDS_JS

    def _build_item(
        self,
        *,
        video_id: str,
        raw_url: str,
        raw_cover: str,
        raw_title: str,
        raw_duration: str,
        tags: list[str],
        raw_code: str = "",
        raw_badge: str = "",
        base_url: str = "",
    ) -> VhubVideoItem | None:
        root = base_url or self.active_base
        full_url = normalize_relative_url(raw_url, root)
        cover_url = normalize_relative_url(raw_cover, root)
        if not full_url or not cover_url or cover_url.startswith("data:"):
            return None
        if is_blocked_ad_url(full_url) or is_blocked_ad_url(cover_url):
            return None

        allow_lb = bool(getattr(self, "_allow_loopback_for_tests", False))
        try:
            safe_url = validate_vhub_url(full_url, allow_loopback_for_tests=allow_lb)
            safe_cover = validate_vhub_url(cover_url, allow_loopback_for_tests=allow_lb)
        except ValueError:
            return None

        title = _clean_text(raw_title) or f"Avple #{video_id}"
        duration = _normalize_duration(raw_duration)
        code = _resolve_av_code(raw_code, title)
        badge = _select_badge(tags, code=code, raw_badge=raw_badge)
        if not is_compliant_vhub_text(title) or not is_compliant_vhub_text(badge):
            return None
        cov_hdrs = tuple(self.cover_headers(safe_cover).items())
        return VhubVideoItem(
            site_key=self.key,
            video_id=video_id,
            title=title,
            url=safe_url,
            cover_url=safe_cover,
            duration=duration,
            badge=badge,
            code=code,
            preview_url="",
            cover_headers=cov_hdrs,
        )

    def parse_catalog_js(
        self,
        payload: Any,
        *,
        base_url: str = "",
        page: int = 1,
    ) -> VhubCatalogPage | None:
        data: Any = payload
        if isinstance(payload, str):
            text = payload.strip()
            if not text:
                return None
            try:
                data = json.loads(text)
            except ValueError:
                return None

        has_next_hint: bool | None = None
        if isinstance(data, dict):
            rows = data.get("items")
            if "has_next" in data:
                has_next_hint = bool(data.get("has_next"))
            else:
                try:
                    tp = int(data.get("total_page") or 0)
                    cp = int(data.get("page") or page or 1)
                    if tp > 0:
                        has_next_hint = cp < tp
                except (TypeError, ValueError):
                    pass
        elif isinstance(data, list):
            rows = data
        else:
            return None

        if not isinstance(rows, list) or not rows:
            return None

        root = self._origin_root(base_url)
        items: list[VhubVideoItem] = []
        seen_ids: set[str] = set()
        for row in rows:
            if not isinstance(row, dict):
                continue
            raw_url = str(row.get("url") or "").strip()
            vid = str(row.get("id") or row.get("_id") or "").strip()
            if not vid and raw_url:
                m_vid = _VIDEO_PATH_RE.search(raw_url)
                if m_vid:
                    vid = m_vid.group(1)
            if not vid:
                continue
            if not raw_url:
                raw_url = f"/video/{vid}"
            if vid in seen_ids:
                continue

            raw_tags = row.get("tags")
            tags = [str(t) for t in raw_tags] if isinstance(raw_tags, list) else []
            item = self._build_item(
                video_id=vid,
                raw_url=raw_url,
                raw_cover=str(row.get("cover") or row.get("cover_url") or row.get("img_preview") or ""),
                raw_title=str(row.get("title") or ""),
                raw_duration=str(row.get("duration") or row.get("timeLengh") or ""),
                tags=tags,
                raw_code=str(row.get("code") or ""),
                raw_badge=str(row.get("badge") or ""),
                base_url=root,
            )
            if item is not None:
                seen_ids.add(vid)
                items.append(item)

        if not items:
            return None

        pg = max(1, int(page or 1))
        has_next = has_next_hint if has_next_hint is not None else (len(items) >= 10)
        return VhubCatalogPage(
            site_key=self.key,
            items=tuple(items),
            page=pg,
            has_next=has_next,
            categories=tuple(self.categories()),
        )

    def parse_catalog_html(self, html: str, *, base_url: str = "", page: int = 1) -> VhubCatalogPage:
        doc = str(html or "")
        pg = max(1, int(page or 1))
        if not doc.strip():
            return VhubCatalogPage(
                site_key=self.key,
                items=(),
                page=pg,
                has_next=False,
                categories=tuple(self.categories()),
            )

        root = self._origin_root(base_url)

        # 1. Decode __NEXT_DATA__ (enrichment index + pagination metadata + fallback rows)
        nd = _parse_next_data(doc)
        next_route = str(nd.get("page") or "")
        props = nd.get("props") if isinstance(nd.get("props"), dict) else {}
        page_props = props.get("pageProps") if isinstance(props.get("pageProps"), dict) else {}
        next_rows = _iter_next_data_rows(nd)
        if not next_rows:
            next_rows = _iter_rsc_fallback_rows(doc)
        next_by_id: dict[str, dict[str, Any]] = {}
        for row in next_rows:
            rid = str(row.get("_id") or row.get("id") or "").strip()
            if rid and rid not in next_by_id:
                next_by_id[rid] = row

        # 2. Parse rendered DOM <li> / <article> cards in exact visual order
        parser = _AvpleCatalogHTMLParser()
        try:
            parser.feed(doc)
        except Exception:  # noqa: BLE001 - best-effort HTML parsing
            pass

        items: list[VhubVideoItem] = []
        seen_ids: set[str] = set()

        for card in parser.cards:
            vid = str(card.get("id") or "").strip()
            if not vid or vid in seen_ids:
                continue
            meta = next_by_id.get(vid, {})
            meta_tags = [str(t) for t in (meta.get("tags") or [])] if isinstance(meta.get("tags"), list) else []
            dom_tags = list(card.get("tags") or [])
            merged_tags = dom_tags + [t for t in meta_tags if t not in dom_tags]

            cover = str(card.get("cover") or meta.get("img_preview") or meta.get("img_normal") or "")
            title = str(card.get("title") or card.get("alt") or meta.get("title") or "")
            duration = str(
                card.get("duration") or meta.get("timeLengh") or meta.get("timeLength") or meta.get("duration") or ""
            )
            item = self._build_item(
                video_id=vid,
                raw_url=str(card.get("url") or f"/video/{vid}"),
                raw_cover=cover,
                raw_title=title,
                raw_duration=duration,
                tags=merged_tags,
                raw_code=str(meta.get("code") or ""),
                base_url=root,
            )
            if item is not None:
                seen_ids.add(vid)
                items.append(item)

        # 3. Fallback: SSR __NEXT_DATA__ or App Router RSC rows if DOM had no rendered cards
        if not items and next_rows:
            for meta in next_rows:
                vid = str(meta.get("_id") or meta.get("id") or "").strip()
                if not vid or vid in seen_ids:
                    continue
                meta_tags = [str(t) for t in (meta.get("tags") or [])] if isinstance(meta.get("tags"), list) else []
                item = self._build_item(
                    video_id=vid,
                    raw_url=f"/video/{vid}",
                    raw_cover=str(meta.get("img_preview") or meta.get("img_normal") or meta.get("cover") or ""),
                    raw_title=str(meta.get("title") or ""),
                    raw_duration=str(meta.get("timeLengh") or meta.get("timeLength") or meta.get("duration") or ""),
                    tags=meta_tags,
                    raw_code=str(meta.get("code") or ""),
                    base_url=root,
                )
                if item is not None:
                    seen_ids.add(vid)
                    items.append(item)

        has_next = self._infer_has_next(doc, page=pg, items_count=len(items), next_route=next_route, page_props=page_props)
        return VhubCatalogPage(
            site_key=self.key,
            items=tuple(items),
            page=pg,
            has_next=has_next,
            categories=tuple(self.categories()),
        )

    def parse_stream_html(self, html: str, item: VhubVideoItem) -> VhubStreamResult | None:
        doc = str(html or "")
        if not doc.strip():
            return None

        challenge = detect_challenge_kind(doc)
        if challenge is not None:
            raise VhubChallengeError(
                f"Avple.TV 需要站点验证（{challenge}）",
                url=item.url or self.active_base,
                kind=challenge,
            )

        allow_lb = bool(getattr(self, "_allow_loopback_for_tests", False))
        referer = item.url or f"{self.active_base}/"
        meta = extract_detail_metadata(doc)
        title = item.title or str(meta.get("title") or "")
        code = item.code or str(meta.get("code") or "") or extract_av_code(title or item.url)

        # 1. Inspect __NEXT_DATA__ instance.play ONLY when it is already an absolute URL
        # (or when an explicit absolute cdn_host / play_host field is provided alongside play).
        # Bare relative paths like "hls/<id>/playlist.m3u8" without an explicit host MUST
        # defer to Tier-2 WebEngine sniffing.
        next_candidates: list[VhubStreamCandidate] = []
        seen_urls: set[str] = set()

        def _push_candidate(cand_raw: str) -> None:
            resolved = normalize_relative_url(cand_raw.replace("\\/", "/").strip(), referer)
            if (
                not resolved
                or not is_direct_media_url(resolved)
                or is_blocked_ad_url(resolved)
                or _PREVIEW_MEDIA_RE.search(resolved)
            ):
                return
            try:
                safe_play = validate_vhub_url(resolved, allow_loopback_for_tests=allow_lb)
            except ValueError:
                return
            if safe_play and safe_play not in seen_urls:
                seen_urls.add(safe_play)
                hls = is_hls_url(safe_play)
                next_candidates.append(
                    VhubStreamCandidate(
                        url=safe_play,
                        label="自适应 HLS" if hls else "MP4 高清",
                        quality="HD",
                        is_hls=hls,
                    )
                )

        raw_play = str(meta.get("play") or "").strip()
        raw_cdn_host = str(meta.get("cdn_host") or "").strip().rstrip("/")
        if raw_play and (raw_play.lower().startswith(("http://", "https://")) or raw_play.startswith("//")):
            _push_candidate(raw_play)
        elif raw_play and raw_cdn_host.lower().startswith(("http://", "https://")):
            _push_candidate(f"{raw_cdn_host}/{raw_play.lstrip('/')}")

        # 2. Scan the rest of the detail HTML (stripping __NEXT_DATA__ so bare relative
        # "hls/.../playlist.m3u8" is never falsely joined onto https://avple.tv/video/...).
        doc_without_next = _NEXT_DATA_SCRIPT_RE.sub("", doc)
        for m_cfg in _PLAYER_CFG_URL_RE.finditer(doc_without_next):
            _push_candidate(m_cfg.group(2))
        for m_b64 in _ATOB_STREAM_RE.finditer(doc_without_next):
            try:
                decoded = base64.b64decode(m_b64.group(2)).decode("utf-8", errors="ignore").strip()
            except Exception:  # noqa: BLE001
                decoded = ""
            if decoded.lower().startswith(("http://", "https://")) and (
                ".m3u8" in decoded.lower() or ".mp4" in decoded.lower()
            ):
                _push_candidate(decoded)

        generic = extract_static_streams(
            doc_without_next,
            base_url=referer,
            default_headers=self.stream_headers("", referer_url=referer),
            allow_loopback_for_tests=allow_lb,
        )

        if next_candidates:
            merged = list(next_candidates)
            if generic is not None:
                for cand in generic.candidates:
                    if cand.url not in seen_urls:
                        seen_urls.add(cand.url)
                        merged.append(cand)
            primary = merged[0]
            return VhubStreamResult(
                url=primary.url,
                headers=self.stream_headers(primary.url, referer_url=referer),
                is_hls=primary.is_hls,
                subtitles=generic.subtitles if generic is not None else (),
                preview_url=(generic.preview_url if generic is not None else "") or item.preview_url,
                candidates=tuple(merged),
                title=title or (generic.title if generic is not None else ""),
                code=code,
            )

        if generic is None:
            return None

        return replace(
            generic,
            headers=self.stream_headers(generic.url, referer_url=referer),
            preview_url=generic.preview_url or item.preview_url,
            title=title or generic.title,
            code=code or generic.code,
        )

    def resolve_stream_static(
        self,
        item: VhubVideoItem,
        *,
        session: Any = None,
        cookies: dict[str, str] | None = None,
        stop: Callable[[], bool] | None = None,
    ) -> VhubStreamResult | None:
        """Tier-1 static stream resolution with failover across ``avple.app`` / ``avple.tv``."""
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
                # Returning None cleanly signals SSR relative-path page -> Tier-2 WebEngine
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
        base_hdrs = {
            "User-Agent": DEFAULT_DESKTOP_UA,
            "Accept": "image/avif,image/webp,image/*;q=0.8,*/*;q=0.8",
        }
        raw = str(cover_url or "").strip()
        host = (urlsplit(raw).hostname or "").lower().rstrip(".") if raw else ""
        if not host or host in _UA_ONLY_COVER_HOSTS:
            return base_hdrs
        if host == "avple.app" or host.endswith(".avple.app"):
            origin = "https://avple.app"
        else:
            origin = (self._matching_mirror_base(raw) or self.active_base or DEFAULT_BASE).rstrip("/")
        return {
            **base_hdrs,
            "Referer": f"{origin}/",
            "Origin": origin,
        }

    def stream_headers(self, stream_url: str, referer_url: str = "") -> dict[str, str]:
        del stream_url, referer_url
        return {"User-Agent": DEFAULT_DESKTOP_UA}

    # ------------------------------------------------------------------ internals
    def _origin_root(self, base_url: str) -> str:
        raw = str(base_url or "").strip()
        if raw:
            sp = urlsplit(raw)
            if sp.scheme and sp.netloc:
                return f"{sp.scheme}://{sp.netloc}"
        return self.active_base

    @staticmethod
    def _infer_has_next(
        html: str,
        *,
        page: int,
        items_count: int,
        next_route: str,
        page_props: dict[str, Any],
    ) -> bool:
        if items_count <= 0:
            return False
        try:
            total_page = int(page_props.get("totalPage") or 0)
        except (TypeError, ValueError):
            total_page = 0

        if next_route == "/":
            # Homepage renders curated sections (totalPage=1); page 2 continues via /tags/139/2/date.
            return items_count >= 10
        if total_page > 0:
            return page < total_page
        next_pg = page + 1
        if (
            f"page={next_pg}" in html
            or f"/{next_pg}/date" in html
            or f"/{next_pg}/default" in html
            or f"/trend/daily/{next_pg}" in html
            or _NEXT_PAGE_LINK_RE.search(html)
        ):
            return True
        return items_count >= 12


def create_adapter() -> AvpleAdapter:
    """Factory returning a configured :class:`AvpleAdapter` instance."""
    return AvpleAdapter()


__all__ = [
    "AvpleAdapter",
    "CANDIDATE_MIRRORS",
    "CARDS_JS",
    "CATEGORIES",
    "DEFAULT_BASE",
    "FALLBACK_MIRRORS",
    "create_adapter",
    "extract_detail_metadata",
]
