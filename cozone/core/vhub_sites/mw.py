"""麻豆社 (madou.club) site adapter for 聚合视频 (vhub).

100% static Tier-1 HTML adapter (Lite-compatible, zero QtWebEngine required):
  * Parses static WordPress catalog HTML (``<article class="excerpt">`` and
    post/video card fallbacks), upgrading ``-240x180`` thumbnails to full 16:9
    HD covers with crisp ``Referer`` + ``Origin`` headers.
  * Resolves streams via a two-hop static HTTP chain with automatic mirror
    failover across ``https://madou.club`` and ``https://www.madou.club``:
      1. Detail page (``https://madou.club/...html``) -> extract embedded
         ``https://dash.madou.club/share/{id}`` (or ``play``/``player``/``vod``
         subdomain / ``data-embed``) iframe URL.
      2. Embed player page (fetched with the detail page as ``Referer``) ->
         extract ``var m3u8`` / ``var main`` + ``var token`` (JWT), ``DPlayer``,
         ``Artplayer``, ``loadSource``, or ``player_aaaa`` to form the verified
         HLS URL.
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
from urllib.parse import quote, unquote, urlsplit, urlunsplit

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
    is_hls_url,
    normalize_relative_url,
    validate_vhub_url,
)
from ..vhub_resolver import extract_static_streams, is_blocked_ad_url

DEFAULT_MIRRORS: tuple[str, ...] = ("https://madou.club",)
FALLBACK_MIRRORS: tuple[str, ...] = ("https://www.madou.club",)
#: Ordered candidate mirror pool: fastest primary ``madou.club`` first, ``www.madou.club`` second.
CANDIDATE_MIRRORS: tuple[str, ...] = (
    "https://madou.club",
    "https://www.madou.club",
)
DEFAULT_EMBED_BASE: str = "https://dash.madou.club"

#: Studio / listing categories verified against madou.club & probe_manifest.json.
CATEGORIES: tuple[tuple[str, str, str], ...] = (
    ("latest", "最新", "/"),
    ("md", "麻豆传媒", "/category/%e9%ba%bb%e8%b1%86%e4%bc%a0%e5%aa%92"),
    ("91cm", "91制片厂", "/category/91%e5%88%b6%e7%89%87%e5%8e%82"),
    ("guodong", "果冻传媒", "/category/%e6%9e%9c%e5%86%bb%e4%bc%a0%e5%aa%92"),
    ("mitao", "蜜桃影像", "/category/%e8%9c%9c%e6%a1%83%e5%bd%b1%e5%83%8f"),
    ("tianmei", "天美传媒", "/category/%e5%a4%a9%e7%be%8e%e4%bc%a0%e5%aa%92"),
    ("xingkong", "星空无限", "/category/%e6%98%9f%e7%a9%ba%e6%97%a0%e9%99%90%e4%bc%a0%e5%aa%92"),
    ("hongkongdoll", "HongKongDoll", "/category/hongkongdoll"),
)

_CATEGORY_PATH_MAP: dict[str, str] = {key: path for key, _label, path in CATEGORIES}

_WS_RE = re.compile(r"\s+")
_TAG_RE = re.compile(r"<[^>]+>")
_WP_THUMB_SIZE_RE = re.compile(r"-\d{2,4}x\d{2,4}(?=\.(?:jpe?g|png|webp)(?:[?#]|$))", re.IGNORECASE)
_PLACEHOLDER_IMG_RE = re.compile(r"(?:/showcase/img/thumb\.png|/thumb\.png(?:[?#]|$))", re.IGNORECASE)
_MW_CODE_RE = re.compile(
    r"(?<![A-Za-z0-9])((?:91)?(?!(?:EP|PART|NO|VOL)\d)[A-Z]{2,6}-?\d{3,5}(?:-\d{1,2})?)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_DURATION_RE = re.compile(r"\b(\d{1,2}:\d{2}(?::\d{2})?)\b")
_DASH_SHARE_URL_RE = re.compile(
    r"((?:https?:)?//(?:dash|play|player|vod)\.madou\.club/(?:share|embed|play)/[A-Za-z0-9_-]+(?:\?[^\s'\"<>]*)?)",
    re.IGNORECASE,
)
_JS_EMBED_VAR_RE = re.compile(
    r"""\b(?:embedUrl|embed_url|iframeUrl|iframe_url|shareUrl)\s*[:=]\s*(['"])([^'"\r\n<>]{8,1024})\1""",
    re.IGNORECASE,
)
_EMBED_M3U8_RE = re.compile(
    r"""(?:var|let|const)\s+(?:m3u8|main|hlsUrl|videoUrl)\s*=\s*(['"])([^'"\r\n<>]+\.(?:m3u8|mp4)(?:\?[^'"\r\n<>]*)?)\1""",
    re.IGNORECASE,
)
_EMBED_TOKEN_RE = re.compile(
    r"""(?:var|let|const)\s+token\s*=\s*(['"])([^'"\r\n<>]*)\1""",
    re.IGNORECASE,
)
_DPLAYER_VIDEO_URL_RE = re.compile(
    r"""(?:video\s*:\s*\{[^{}]*?\burl|Artplayer\s*\(\s*\{[^{}]*?\burl)\s*:\s*(['"])([^'"\r\n<>]+\.(?:m3u8|mp4)(?:\?[^'"\r\n<>]*)?)\1""",
    re.IGNORECASE | re.DOTALL,
)
_LOAD_SOURCE_RE = re.compile(
    r"""(?:loadSource|attachSource)\s*\(\s*(['"])([^'"\r\n<>]+\.(?:m3u8|mp4)(?:\?[^'"\r\n<>]*)?)\1\s*\)""",
    re.IGNORECASE,
)
_PLAYER_AAAA_RE = re.compile(
    r"""(?:var\s+)?(?:player_aaaa|player_data)\s*=\s*(\{.*?\})\s*(?:;|</script>)""",
    re.IGNORECASE | re.DOTALL,
)
_TITLE_TAG_RE = re.compile(r"<title\b[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_EMBED_TITLE_SUFFIX_RE = re.compile(r"(?:\.(?:mp4|m3u8|mkv|avi))?\s*在线播放\s*$", re.IGNORECASE)
_SITE_TITLE_SUFFIX_RE = re.compile(r"\s*[-–—|]\s*麻豆社\s*$")


def _clean_text(raw: str, *, max_len: int = 200) -> str:
    txt = html_unescape(_TAG_RE.sub("", str(raw or "")))
    txt = _WS_RE.sub(" ", txt).strip()
    return txt[:max_len]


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


def _upgrade_cover_url(url: str) -> str:
    """Strip WordPress ``-240x180`` thumbnail suffix to obtain the 16:9 HD cover."""
    return _WP_THUMB_SIZE_RE.sub("", str(url or "").strip())


def extract_mw_code(title: str, slug: str = "") -> str:
    """Extract canonical studio/AV code (e.g. ``MD0362``, ``MDWP0034``, ``MD0180-4``)."""
    for candidate in (title, unquote(str(slug or ""))):
        raw = str(candidate or "").strip()
        if not raw:
            continue
        std = extract_av_code(raw)
        if std:
            return std
        m = _MW_CODE_RE.search(raw)
        if m:
            return m.group(1).upper()
    return ""


def _extract_page_title(html: str) -> str:
    m = _TITLE_TAG_RE.search(str(html or "")[:16_000])
    if not m:
        return ""
    title = _clean_text(m.group(1), max_len=200)
    title = _EMBED_TITLE_SUFFIX_RE.sub("", title).strip()
    title = _SITE_TITLE_SUFFIX_RE.sub("", title).strip()
    return title


def _decode_player_aaaa_url(doc: str) -> str:
    for m in _PLAYER_AAAA_RE.finditer(doc):
        try:
            obj = json.loads(m.group(1))
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        enc = int(obj.get("encrypt") or 0)
        val = str(obj.get("url") or "").strip()
        if not val:
            continue
        if enc == 1:
            val = unquote(val)
        elif enc == 2:
            try:
                val = unquote(base64.b64decode(val).decode("utf-8", errors="ignore"))
            except Exception:  # noqa: BLE001
                val = unquote(val)
        if val:
            return _unescape_js_url(val)
    return ""


class _MwCatalogParser(HTMLParser):
    """Stdlib HTML parser for madou.club WordPress ``<article class="excerpt">`` / card blocks."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.cards: list[dict[str, str]] = []
        self.saw_next_li: bool = False
        self.has_next_link: bool = False

        self._card_tag: str = ""
        self._card_depth: int = 0
        self._cur: dict[str, str] | None = None
        self._in_heading: bool = False
        self._heading_tag: str = ""
        self._in_h2_a: bool = False
        self._title_buf: list[str] = []
        self._in_cat_a: bool = False
        self._cat_buf: list[str] = []
        self._in_hot_time: bool = False
        self._hot_buf: list[str] = []
        self._in_duration: bool = False
        self._dur_buf: list[str] = []
        self._in_next_li: bool = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        amap = {k.lower(): (v or "").strip() for k, v in attrs if k}
        classes = set(amap.get("class", "").lower().split())

        is_card_open = (
            (t == "article" and bool(classes & {"excerpt", "post", "video-card"}))
            or (t == "div" and bool(classes & {"video-item", "post-card"}))
        )
        if self._card_depth > 0 and t == self._card_tag:
            self._card_depth += 1
            return
        if self._card_depth == 0 and is_card_open:
            self._card_tag = t
            self._card_depth = 1
            self._cur = {
                "thumb_href": "",
                "title_href": "",
                "cover": "",
                "img_alt": "",
                "title": "",
                "pid": "",
                "cat_badge": "",
                "hot_badge": "",
                "duration": "",
            }
            return

        if t == "li" and "next-page" in classes:
            self.saw_next_li = True
            self._in_next_li = True
            return

        if t in ("a", "link") and "next" in amap.get("rel", "").lower().split():
            href = amap.get("href", "")
            if href and not href.startswith(("#", "javascript:")):
                self.has_next_link = True

        if t == "a" and self._in_next_li:
            href = amap.get("href", "")
            if href and not href.startswith(("#", "javascript:")):
                self.has_next_link = True

        if self._cur is None:
            return

        if t in ("h2", "h3"):
            self._in_heading = True
            self._heading_tag = t
            return

        if t == "a":
            href = amap.get("href", "")
            pid = amap.get("data-pid", "")
            if pid and not self._cur["pid"]:
                self._cur["pid"] = pid
            if ("thumbnail" in classes or "thumb" in classes) and href and not self._cur["thumb_href"]:
                self._cur["thumb_href"] = href
            if self._in_heading:
                if href and not self._cur["title_href"]:
                    self._cur["title_href"] = href
                self._in_h2_a = True
                self._title_buf = []
                if amap.get("title") and not self._cur["title"]:
                    self._cur["title"] = amap["title"]
            elif "category" in amap.get("rel", "").lower().split():
                self._in_cat_a = True
                self._cat_buf = []
            elif href and not self._cur["thumb_href"] and href.lower().endswith(".html"):
                self._cur["thumb_href"] = href
            return

        if t == "img" and not self._cur["cover"]:
            for attr_name in ("data-src", "data-original", "data-lazy-src", "src"):
                val = amap.get(attr_name, "")
                if not val or val.startswith("data:") or _PLACEHOLDER_IMG_RE.search(val):
                    continue
                self._cur["cover"] = val
                break
            if amap.get("alt") and not self._cur["img_alt"]:
                self._cur["img_alt"] = amap["alt"]
            return

        if t == "time" and "hot" in classes:
            self._in_hot_time = True
            self._hot_buf = []
            return

        if t == "span" and any(tok in classes for tok in ("duration", "video-duration", "time")):
            self._in_duration = True
            self._dur_buf = []

    def handle_data(self, data: str) -> None:
        if not data or self._cur is None:
            return
        if self._in_h2_a:
            self._title_buf.append(data)
        if self._in_cat_a:
            self._cat_buf.append(data)
        if self._in_hot_time:
            self._hot_buf.append(data)
        if self._in_duration:
            self._dur_buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "li" and self._in_next_li:
            self._in_next_li = False
            return

        if self._cur is None:
            return

        if t == "a":
            if self._in_h2_a:
                txt = _WS_RE.sub(" ", "".join(self._title_buf)).strip()
                if txt:
                    self._cur["title"] = txt
                self._in_h2_a = False
                self._title_buf = []
            if self._in_cat_a:
                txt = _WS_RE.sub(" ", "".join(self._cat_buf)).strip()
                if txt and not self._cur["cat_badge"]:
                    self._cur["cat_badge"] = txt
                self._in_cat_a = False
                self._cat_buf = []
            return

        if self._in_heading and t == self._heading_tag:
            self._in_heading = False
            self._heading_tag = ""
            self._in_h2_a = False
            return

        if t == "time" and self._in_hot_time:
            txt = _WS_RE.sub(" ", "".join(self._hot_buf)).strip()
            if txt and not self._cur["hot_badge"]:
                self._cur["hot_badge"] = txt
            self._in_hot_time = False
            self._hot_buf = []
            return

        if t == "span" and self._in_duration:
            txt = _WS_RE.sub(" ", "".join(self._dur_buf)).strip()
            m_dur = _DURATION_RE.search(txt)
            if m_dur and not self._cur["duration"]:
                self._cur["duration"] = m_dur.group(1)
            self._in_duration = False
            self._dur_buf = []
            return

        if self._card_depth > 0 and t == self._card_tag:
            self._card_depth -= 1
            if self._card_depth == 0:
                self.cards.append(self._cur)
                self._cur = None
                self._card_tag = ""
                self._in_heading = False
                self._heading_tag = ""
                self._in_h2_a = False
                self._in_cat_a = False
                self._in_hot_time = False
                self._in_duration = False


class _MwIframeParser(HTMLParser):
    """Stdlib HTML parser collecting ``<iframe>`` and ``data-embed`` player URLs."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._article_content_depth: int = 0
        self.iframes: list[tuple[bool, str]] = []  # (in_article_content, raw_src)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        amap = {k.lower(): (v or "").strip() for k, v in attrs if k}
        classes = set(amap.get("class", "").lower().split())

        if t == "article":
            if self._article_content_depth > 0:
                self._article_content_depth += 1
            elif "article-content" in classes:
                self._article_content_depth = 1
            return

        if t == "iframe":
            for key in ("src", "data-src", "data-lazy-src", "data-embed"):
                val = amap.get(key, "")
                if val and not val.lower().startswith(("about:", "javascript:", "data:")):
                    self.iframes.append((self._article_content_depth > 0, val))
                    break
        elif amap.get("data-embed") or amap.get("data-player-url"):
            val = amap.get("data-embed") or amap.get("data-player-url") or ""
            if val and not val.lower().startswith(("about:", "javascript:", "data:")):
                self.iframes.append((self._article_content_depth > 0, val))

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "article" and self._article_content_depth > 0:
            self._article_content_depth -= 1


class MwAdapter(VhubSiteAdapter):
    """麻豆社 (madou.club) Lite-compatible static HTML + two-hop embed HLS adapter."""

    key: str = "mw"
    title: str = "麻豆社"
    mirrors: tuple[str, ...] = DEFAULT_MIRRORS
    fallback_mirrors: tuple[str, ...] = FALLBACK_MIRRORS
    embed_base: str = DEFAULT_EMBED_BASE
    requires_webengine_catalog: bool = False
    requires_webengine_stream: bool = False

    def __init__(
        self,
        *,
        mirrors: tuple[str, ...] | None = None,
        timeout: float = 10.0,
        allow_loopback_for_tests: bool = False,
    ) -> None:
        self._allow_loopback_for_tests = bool(allow_loopback_for_tests)
        self.timeout = float(timeout)
        if mirrors is not None:
            valid: list[str] = []
            for raw in mirrors:
                u = str(raw or "").strip().rstrip("/")
                if not u:
                    continue
                safe = validate_vhub_url(u, allow_loopback_for_tests=self._allow_loopback_for_tests)
                if safe not in valid:
                    valid.append(safe)
            if valid:
                self.mirrors = tuple(valid)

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
        return [VhubCategory(key=k, label=label, path_or_tid=path) for k, label, path in CATEGORIES]

    def build_list_url(self, category: str = "", page: int = 1, base: str | None = None) -> str:
        root = (base or self.active_base).rstrip("/")
        pg = max(1, int(page or 1))
        cat = str(category or "").strip()
        path = _CATEGORY_PATH_MAP.get(cat)
        if path is None:
            if cat.startswith("/category/"):
                path = cat
            else:
                path = "/"
        clean_path = path.rstrip("/")
        if not clean_path:
            return f"{root}/" if pg <= 1 else f"{root}/page/{pg}"
        return f"{root}{clean_path}" if pg <= 1 else f"{root}{clean_path}/page/{pg}"

    def build_search_url(self, query: str, page: int = 1, base: str | None = None) -> str:
        root = (base or self.active_base).rstrip("/")
        pg = max(1, int(page or 1))
        q_raw = str(query or "").strip()
        if not q_raw:
            return self.build_list_url("latest", page=pg, base=root)
        encoded = quote(q_raw, safe="")
        if pg <= 1:
            return f"{root}/?s={encoded}"
        return f"{root}/page/{pg}?s={encoded}"

    def parse_catalog_html(self, html: str, *, base_url: str = "", page: int = 1) -> VhubCatalogPage:
        doc = str(html or "")
        pg = max(1, int(page or 1))
        root = str(base_url or "").strip() or f"{self.active_base}/"

        challenge = detect_challenge_kind(doc)
        if challenge is not None:
            raise VhubChallengeError(
                f"麻豆社 需要站点验证（{challenge}）",
                url=root,
                kind=challenge,
            )

        parser = _MwCatalogParser()
        try:
            parser.feed(doc)
            parser.close()
        except Exception:  # noqa: BLE001 - tolerate malformed trailing HTML
            pass

        allow_lb = bool(getattr(self, "_allow_loopback_for_tests", False))
        items: list[VhubVideoItem] = []
        seen_urls: set[str] = set()

        for card in parser.cards:
            raw_href = card["thumb_href"] or card["title_href"]
            raw_cover = card["cover"]
            if not raw_href or not raw_cover:
                continue

            full_url = normalize_relative_url(raw_href, root)
            cover_url = _upgrade_cover_url(normalize_relative_url(raw_cover, root))
            if not full_url or not cover_url or full_url in seen_urls:
                continue
            if is_blocked_ad_url(full_url) or is_blocked_ad_url(cover_url):
                continue
            try:
                safe_url = validate_vhub_url(full_url, allow_loopback_for_tests=allow_lb)
                safe_cover = validate_vhub_url(cover_url, allow_loopback_for_tests=allow_lb)
            except ValueError:
                continue

            slug = urlsplit(safe_url).path.rstrip("/").rsplit("/", 1)[-1]
            if slug.lower().endswith(".html"):
                slug = slug[:-5]

            title = _clean_text(card["title"] or card["img_alt"], max_len=200)
            if not title:
                title = _clean_text(unquote(slug).replace("-", " "), max_len=200) or safe_url

            badge = _clean_text(card["cat_badge"] or card["hot_badge"], max_len=24) or "中文剧情"
            if not is_compliant_vhub_text(title) or not is_compliant_vhub_text(badge):
                continue

            seen_urls.add(safe_url)
            duration = card["duration"]
            code = extract_mw_code(title, slug=slug)
            video_id = card["pid"] or slug or safe_url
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
                    cover_headers=cov_hdrs,
                )
            )

        if parser.has_next_link:
            has_next = True
        elif parser.saw_next_li:
            has_next = False
        elif f"/page/{pg + 1}" in doc:
            has_next = True
        else:
            has_next = len(items) >= 20

        return VhubCatalogPage(
            site_key=self.key,
            items=tuple(items),
            page=pg,
            has_next=has_next,
            categories=tuple(self.categories()),
        )

    def extract_embed_url(self, html: str, *, base_url: str = "") -> str:
        """Hop 1: extract the ``dash.madou.club/share/{id}`` (or player) embed URL from detail HTML."""
        doc = str(html or "")
        root = str(base_url or "").strip() or f"{self.active_base}/"

        challenge = detect_challenge_kind(doc)
        if challenge is not None:
            raise VhubChallengeError(
                f"麻豆社 需要站点验证（{challenge}）",
                url=root,
                kind=challenge,
            )

        allow_lb = bool(getattr(self, "_allow_loopback_for_tests", False))
        parser = _MwIframeParser()
        try:
            parser.feed(doc)
            parser.close()
        except Exception:  # noqa: BLE001
            pass

        scored: list[tuple[int, str]] = []
        seen: set[str] = set()

        def _consider(raw_src: str, *, in_article: bool) -> None:
            cleaned = _unescape_js_url(raw_src)
            if cleaned.lower().endswith((".m3u8", ".mp4")) or ".m3u8?" in cleaned.lower():
                return
            resolved = normalize_relative_url(cleaned, root)
            if not resolved or resolved in seen or is_blocked_ad_url(resolved):
                return
            try:
                safe = validate_vhub_url(resolved, allow_loopback_for_tests=allow_lb)
            except ValueError:
                return
            seen.add(safe)
            sp = urlsplit(safe)
            host = (sp.hostname or "").lower()
            path = (sp.path or "").lower()
            score = 0
            if host == "dash.madou.club" or (
                host.endswith(".madou.club") and any(tok in path for tok in ("/share/", "/embed/", "/play/"))
            ):
                score += 100
            elif "/share/" in path:
                score += 70
            elif any(tok in path for tok in ("/embed/", "/player/", "/play/")):
                score += 30
            if in_article:
                score += 50
            if score > 0:
                scored.append((score, safe))

        for in_article, raw_src in parser.iframes:
            _consider(raw_src, in_article=in_article)

        for m in _DASH_SHARE_URL_RE.finditer(doc):
            _consider(m.group(1), in_article=True)

        for m_var in _JS_EMBED_VAR_RE.finditer(doc):
            _consider(m_var.group(2), in_article=True)

        aaaa_url = _decode_player_aaaa_url(doc)
        if aaaa_url and not aaaa_url.lower().endswith((".m3u8", ".mp4")) and ".m3u8?" not in aaaa_url.lower():
            _consider(aaaa_url, in_article=True)

        if not scored:
            return ""
        scored.sort(key=lambda pair: pair[0], reverse=True)
        return scored[0][1]

    def parse_embed_html(
        self,
        embed_html: str,
        item: VhubVideoItem,
        *,
        embed_url: str = "",
    ) -> VhubStreamResult | None:
        """Hop 2: parse JWT ``m3u8?token=`` stream URL from ``dash.madou.club/share/{id}`` HTML."""
        doc = str(embed_html or "")
        resolve_base = str(embed_url or "").strip() or self.embed_base

        challenge = detect_challenge_kind(doc)
        if challenge is not None:
            raise VhubChallengeError(
                f"麻豆社 播放页需要站点验证（{challenge}）",
                url=embed_url or item.url or self.embed_base,
                kind=challenge,
            )

        if not doc.strip():
            return None

        allow_lb = bool(getattr(self, "_allow_loopback_for_tests", False))
        raw_stream = ""
        m_m3u8 = _EMBED_M3U8_RE.search(doc)
        if m_m3u8:
            raw_stream = _unescape_js_url(m_m3u8.group(2))
        else:
            m_dp = _DPLAYER_VIDEO_URL_RE.search(doc) or _LOAD_SOURCE_RE.search(doc)
            if m_dp:
                raw_stream = _unescape_js_url(m_dp.group(2))
            else:
                aaaa_u = _decode_player_aaaa_url(doc)
                if aaaa_u and (".m3u8" in aaaa_u.lower() or ".mp4" in aaaa_u.lower()):
                    raw_stream = aaaa_u

        page_title = _extract_page_title(doc)
        title = item.title or page_title
        code = item.code or extract_mw_code(title, slug=item.video_id)
        ref_for_headers = embed_url or f"{self.embed_base}/"

        if raw_stream:
            full_stream = normalize_relative_url(raw_stream, resolve_base)
            m_tok = _EMBED_TOKEN_RE.search(doc)
            token = _unescape_js_url(m_tok.group(2)) if m_tok else ""
            if token and "token=" not in (urlsplit(full_stream).query or ""):
                sep = "&" if "?" in full_stream else "?"
                full_stream = f"{full_stream}{sep}token={token}"

            if full_stream and not is_blocked_ad_url(full_stream):
                try:
                    safe_stream = validate_vhub_url(full_stream, allow_loopback_for_tests=allow_lb)
                except ValueError:
                    safe_stream = ""
                if safe_stream:
                    hls = is_hls_url(safe_stream)
                    cand = VhubStreamCandidate(
                        url=safe_stream,
                        label="HLS 高清" if hls else "MP4 高清",
                        quality="HD",
                        is_hls=hls,
                    )
                    return VhubStreamResult(
                        url=safe_stream,
                        headers=self.stream_headers(safe_stream, referer_url=ref_for_headers),
                        is_hls=hls,
                        preview_url=item.preview_url,
                        candidates=(cand,),
                        title=title,
                        code=code,
                    )

        fallback = extract_static_streams(
            doc,
            base_url=resolve_base,
            default_headers=self.stream_headers("", referer_url=ref_for_headers),
            allow_loopback_for_tests=allow_lb,
        )
        if fallback is None:
            return None
        return replace(
            fallback,
            headers=self.stream_headers(fallback.url, referer_url=ref_for_headers),
            preview_url=fallback.preview_url or item.preview_url,
            title=title or fallback.title,
            code=code or fallback.code,
        )

    def parse_stream_html(self, html: str, item: VhubVideoItem) -> VhubStreamResult | None:
        """Pure offline stream parser for embed HTML or inline detail streams.

        Returns ``None`` when ``html`` is a two-hop detail page that only embeds
        a ``dash.madou.club/share/{id}`` iframe (use :meth:`extract_embed_url` +
        :meth:`parse_embed_html` or :meth:`resolve_stream_static` for the full
        two-hop chain).
        """
        doc = str(html or "")
        challenge = detect_challenge_kind(doc)
        if challenge is not None:
            raise VhubChallengeError(
                f"麻豆社 需要站点验证（{challenge}）",
                url=item.url or self.active_base,
                kind=challenge,
            )

        if not doc.strip():
            return None

        if _EMBED_M3U8_RE.search(doc) or _DPLAYER_VIDEO_URL_RE.search(doc) or _LOAD_SOURCE_RE.search(doc):
            embed_hint = item.url if ".madou.club" in str(item.url or "").lower() and "/share/" in str(item.url or "") else ""
            res = self.parse_embed_html(doc, item, embed_url=embed_hint)
            if res is not None:
                return res

        referer = item.url or f"{self.active_base}/"
        allow_lb = bool(getattr(self, "_allow_loopback_for_tests", False))
        res = extract_static_streams(
            doc,
            base_url=referer,
            default_headers=self.stream_headers("", referer_url=referer),
            allow_loopback_for_tests=allow_lb,
        )
        if res is None:
            return None
        title = item.title or res.title
        code = item.code or res.code or extract_mw_code(title, slug=item.video_id)
        return replace(
            res,
            headers=self.stream_headers(res.url, referer_url=referer),
            preview_url=res.preview_url or item.preview_url,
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
        """Tier-1 two-hop static resolution with mirror failover: detail HTML -> share iframe -> JWT HLS."""
        if item.direct_play_url:
            return super().resolve_stream_static(item, session=session, cookies=cookies, stop=stop)

        if not item.url:
            return None
        if stop is not None and stop():
            raise RuntimeError("已取消")

        matched_base = self._matching_mirror_base(item.url)
        ordered = self._ordered_mirrors() if matched_base else ()
        tracker = _get_health_tracker() if (ordered and self.key) else None

        if len(ordered) <= 1:
            attempt_bases = [matched_base or self.active_base]
        else:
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
                raise RuntimeError("已取消")
            eff_base = (base or self.active_base).rstrip("/")
            target_url = (
                item.url
                if (not matched_base or eff_base == matched_base)
                else _rewrite_origin(item.url, eff_base)
            )
            t0 = time.perf_counter()
            try:
                detail_html, detail_final_url = self._http_get_text(
                    target_url,
                    session=session,
                    cookies=cookies,
                    stop=stop,
                    referer=f"{eff_base}/",
                )
                eff_item = item if (not matched_base or eff_base == matched_base) else replace(
                    item, url=detail_final_url or target_url
                )
                direct_res = self.parse_stream_html(detail_html, eff_item)
                if direct_res is not None:
                    elapsed_ms = max(1, int(round((time.perf_counter() - t0) * 1000.0)))
                    if tracker is not None and self.key:
                        tracker.record_success(self.key, eff_base if idx > 0 else "", elapsed_ms)
                    return direct_res

                embed_url = self.extract_embed_url(detail_html, base_url=detail_final_url or target_url)
                if not embed_url:
                    return None

                if stop is not None and stop():
                    raise RuntimeError("已取消")

                embed_referer = detail_final_url or target_url or f"{eff_base}/"
                embed_html, embed_final_url = self._http_get_text(
                    embed_url,
                    session=session,
                    cookies=cookies,
                    stop=stop,
                    referer=embed_referer,
                )
                resolved = self.parse_embed_html(
                    embed_html,
                    eff_item,
                    embed_url=embed_final_url or embed_url,
                )
                elapsed_ms = max(1, int(round((time.perf_counter() - t0) * 1000.0)))
                if tracker is not None and self.key:
                    tracker.record_success(self.key, eff_base if idx > 0 else "", elapsed_ms)
                return resolved
            except VhubChallengeError as exc:
                last_challenge = exc
                if tracker is not None and self.key and not (stop is not None and stop()):
                    tracker.record_failure(self.key, eff_base, f"challenge:{exc.kind}")
            except Exception as exc:  # noqa: BLE001
                if stop is not None and stop():
                    raise
                last_exc = exc
                if tracker is not None and self.key:
                    tracker.record_failure(self.key, eff_base, str(exc)[:120])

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
        ref = str(referer_url or "").strip()
        if not ref:
            sp_s = urlsplit(str(stream_url or "").strip())
            if sp_s.scheme and sp_s.netloc:
                ref = f"{sp_s.scheme}://{sp_s.netloc}/"
            else:
                ref = f"{self.embed_base}/"
        sp = urlsplit(ref)
        origin = f"{sp.scheme}://{sp.netloc}" if sp.scheme and sp.netloc else self.embed_base
        referer = ref if (sp.path and sp.path != "/") else f"{origin}/"
        return {
            "User-Agent": DEFAULT_DESKTOP_UA,
            "Referer": referer,
            "Origin": origin,
        }


def create_adapter() -> MwAdapter:
    """Create the built-in 麻豆社 (``mw``) site adapter instance."""
    return MwAdapter()


__all__ = [
    "CANDIDATE_MIRRORS",
    "CATEGORIES",
    "DEFAULT_EMBED_BASE",
    "DEFAULT_MIRRORS",
    "FALLBACK_MIRRORS",
    "MwAdapter",
    "create_adapter",
    "extract_mw_code",
]
