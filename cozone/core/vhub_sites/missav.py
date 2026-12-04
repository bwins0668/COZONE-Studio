"""MissAV site adapter for 聚合视频 (vhub).

Wraps :mod:`cozone.core.vhub_missav` for catalog parsing (keeping the legacy
module 100% compatible with ``tests/test_vhub_missav.py``), fixes real search
routing to ``/search/{keyword}``, orders fastest live static mirrors ahead of
Cloudflare-gated mirrors, and statically unpacks Dean Edwards packed JS (plus
UUID/template-literal/Plyr fallbacks) from detail HTML to extract direct
``c.surrit.com`` HLS streams with crisp ``Referer`` / ``Origin`` / ``User-Agent``
headers.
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

from .. import vhub_missav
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

DEFAULT_MIRRORS: tuple[str, ...] = (
    "https://missav.live",
    "https://missav123.com",
    "https://missav.ws",
    "https://missav.ai",
)
FALLBACK_MIRRORS: tuple[str, ...] = (
    "https://missav01.com",
    "https://thisav2.com",
)
#: Ordered candidate mirror pool: live static HTTP-200 mirrors first, CF-gated mirrors last.
CANDIDATE_MIRRORS: tuple[str, ...] = (
    "https://missav.live",
    "https://missav123.com",
    "https://missav01.com",
    "https://thisav2.com",
    "https://missav.ws",
    "https://missav.ai",
)

_NEXT_PAGE_RE = re.compile(r'rel=["\']next["\']|\?page=\d+', re.IGNORECASE)
_FALLBACK_CARD_SPLIT_RE = re.compile(
    r'class=["\'][^"\']*\b(?:thumbnail|video-card|aspect-w-16)\b[^"\']*["\']',
    re.IGNORECASE,
)
_HREF_ATTR_RE = re.compile(r'(?<![:\w-])href=["\']([^"\']+)["\']', re.IGNORECASE)
_IMG_TAG_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE | re.DOTALL)
_ATTR_PAIR_RE = re.compile(r'([a-zA-Z0-9_:-]+)\s*=\s*(?:"([^"]*)"|\'([^\']*)\')')
_PREVIEW_VIDEO_RE = re.compile(
    r'<video\b[^>]*?(?<![:\w-])(?:data-src|src)=["\']([^"\']+)["\']',
    re.IGNORECASE | re.DOTALL,
)
_TITLE_ANCHOR_RE = re.compile(
    r'<a\b[^>]*\bclass=["\'][^"\']*\b(?:text-secondary|video-title|line-clamp-2)\b[^"\']*["\'][^>]*>(.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)
_DURATION_SPAN_RE = re.compile(
    r"<span\b[^>]*>\s*(\d{1,3}:\d{2}(?::\d{2})?)\s*</span>",
    re.IGNORECASE,
)
_BADGE_SPAN_RE = re.compile(
    r"bottom-1\s+left-1[^>]*>\s*([^<]{1,16})\s*</span>",
    re.IGNORECASE | re.DOTALL,
)
_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")

_UUID_RE = re.compile(
    r"\b([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b",
    re.IGNORECASE,
)
_SURRIT_HOST_RE = re.compile(
    r"\b((?:[a-z0-9-]+\.)?(?:surrit|nineyu)\.com)\b",
    re.IGNORECASE,
)
_ATOB_CALL_RE = re.compile(
    r"""atob\s*\(\s*(['"])([A-Za-z0-9+/=]{16,4096})\1\s*\)""",
    re.IGNORECASE,
)
_JSONLD_CONTENT_URL_RE = re.compile(
    r'"contentUrl"\s*:\s*"(https?:[^"\r\n<>]+\.(?:m3u8|mp4)[^"\r\n<>]*)"',
    re.IGNORECASE,
)


def _clean_text(raw: str, *, max_len: int = 160) -> str:
    txt = html_unescape(_TAG_STRIP_RE.sub("", str(raw or ""))).strip()
    return _WS_RE.sub(" ", txt)[:max_len]


def _rewrite_origin(url: str, base_mirror: str) -> str:
    sp = urlsplit(url)
    mb = urlsplit(base_mirror)
    if not mb.scheme or not mb.netloc:
        return url
    return urlunsplit((mb.scheme, mb.netloc, sp.path, sp.query, sp.fragment))


def _parse_img_attrs(tag_html: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for m in _ATTR_PAIR_RE.finditer(tag_html):
        key = m.group(1).lower()
        val = m.group(2) if m.group(2) is not None else (m.group(3) or "")
        out[key] = html_unescape(val).strip()
    return out


class MissAvAdapter(VhubSiteAdapter):
    """MissAV catalog & static-unpacker stream adapter.

    Prioritizes static-accessible mirrors (``missav.live``, ``missav123.com``,
    ``missav01.com``, ``thisav2.com``) so catalog & stream resolution run
    statically on both Full and Lite builds, while automatically falling back
    to Cloudflare mirrors + WebEngine on challenge.
    """

    key: str = "missav"
    title: str = "MissAV"
    mirrors: tuple[str, ...] = DEFAULT_MIRRORS
    fallback_mirrors: tuple[str, ...] = FALLBACK_MIRRORS
    requires_webengine_catalog: bool = False
    requires_webengine_stream: bool = False

    def __init__(
        self,
        *,
        mirrors: tuple[str, ...] | None = None,
        timeout: float | tuple[float, float] | None = None,
        allow_loopback_for_tests: bool = False,
    ) -> None:
        self._allow_loopback_for_tests = bool(allow_loopback_for_tests)
        if timeout is not None:
            self.timeout = timeout
        if mirrors is not None:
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
        return [VhubCategory(key=k, label=label, path_or_tid=path) for k, label, path in vhub_missav.CATEGORIES]

    def build_list_url(self, category: str = "", page: int = 1, base: str | None = None) -> str:
        cat = str(category or "").strip() or vhub_missav.CATEGORY_KEYS[0]
        return vhub_missav.list_url(cat, page=max(1, int(page or 1)), base=(base or self.active_base))

    def build_search_url(self, query: str, page: int = 1, base: str | None = None) -> str:
        """Real MissAV search route ``/search/{keyword}`` (keeps vhub_missav.search_url untouched)."""
        q = quote(str(query or "").strip(), safe="")
        root = (base or self.active_base).rstrip("/")
        url = f"{root}/search/{q}" if q else f"{root}/new"
        pg = max(1, int(page or 1))
        if pg > 1:
            url = f"{url}?page={pg}"
        return url

    def catalog_js(self) -> str | None:
        return vhub_missav.CARDS_JS

    def _cards_to_page(
        self,
        cards: list[vhub_missav.MissAvCard],
        *,
        page: int,
        html_hint: str = "",
    ) -> VhubCatalogPage:
        allow_lb = bool(getattr(self, "_allow_loopback_for_tests", False))
        items: list[VhubVideoItem] = []
        seen_urls: set[str] = set()
        for card in cards:
            if not card.url or not card.cover:
                continue
            if is_blocked_ad_url(card.url) or is_blocked_ad_url(card.cover):
                continue
            try:
                safe_url = validate_vhub_url(card.url, allow_loopback_for_tests=allow_lb)
                safe_cover = validate_vhub_url(card.cover, allow_loopback_for_tests=allow_lb)
            except ValueError:
                continue
            if safe_url in seen_urls:
                continue
            slug = safe_url.rstrip("/").rsplit("/", 1)[-1]
            title = card.title or slug
            if not is_compliant_vhub_text(title) or not is_compliant_vhub_text(card.badge):
                continue
            safe_preview = ""
            if card.preview and not is_blocked_ad_url(card.preview):
                try:
                    safe_preview = validate_vhub_url(card.preview, allow_loopback_for_tests=allow_lb)
                except ValueError:
                    safe_preview = ""
            seen_urls.add(safe_url)
            code = extract_av_code(title) or extract_av_code(slug)
            cov_hdrs = tuple(self.cover_headers(safe_cover).items())
            items.append(
                VhubVideoItem(
                    site_key=self.key,
                    video_id=slug or safe_url,
                    title=title,
                    url=safe_url,
                    cover_url=safe_cover,
                    duration=card.duration,
                    badge=card.badge,
                    code=code,
                    preview_url=safe_preview,
                    cover_headers=cov_hdrs,
                )
            )
        pg = max(1, int(page or 1))
        has_next = len(items) >= 10
        if html_hint and f"page={pg + 1}" in html_hint:
            has_next = True
        elif html_hint and not has_next and _NEXT_PAGE_RE.search(html_hint) and items:
            has_next = True
        return VhubCatalogPage(
            site_key=self.key,
            items=tuple(items),
            page=pg,
            has_next=has_next,
            categories=tuple(self.categories()),
        )

    def _parse_fallback_cards_html(self, html: str, *, base_url: str = "") -> list[vhub_missav.MissAvCard]:
        """Fallback card parser tolerating relative hrefs, single quotes, and reordered img attributes."""
        root = str(base_url or self.active_base).strip() or self.active_base
        cards: list[vhub_missav.MissAvCard] = []
        for chunk in _FALLBACK_CARD_SPLIT_RE.split(html)[1:]:
            window = chunk[:6000]
            m_href = _HREF_ATTR_RE.search(window)
            m_img = _IMG_TAG_RE.search(window)
            if not (m_href and m_img):
                continue
            raw_href = m_href.group(1).strip()
            if not raw_href or raw_href.startswith(("#", "javascript:", "mailto:")):
                continue
            full_url = normalize_relative_url(raw_href, root)
            if not full_url:
                continue

            attrs = _parse_img_attrs(m_img.group(0))
            raw_cov = (
                attrs.get("data-src")
                or attrs.get("data-original")
                or attrs.get("data-lazy-src")
                or ""
            )
            if not raw_cov or raw_cov.lower().startswith("data:"):
                src_cand = attrs.get("src", "")
                if src_cand and not src_cand.lower().startswith("data:"):
                    raw_cov = src_cand
            if not raw_cov and attrs.get("srcset"):
                raw_cov = attrs["srcset"].split(",")[0].strip().split(" ")[0]
            full_cov = normalize_relative_url(raw_cov, root)
            if not full_cov:
                continue

            m_title = _TITLE_ANCHOR_RE.search(window)
            title = _clean_text(m_title.group(1)) if m_title else _clean_text(attrs.get("alt", ""))
            m_dur = _DURATION_SPAN_RE.search(window)
            m_badge = _BADGE_SPAN_RE.search(window)
            m_prev = _PREVIEW_VIDEO_RE.search(window)
            full_prev = normalize_relative_url(m_prev.group(1).strip(), root) if m_prev else ""

            cards.append(
                vhub_missav.MissAvCard(
                    url=full_url,
                    cover=full_cov,
                    title=title,
                    duration=m_dur.group(1).strip() if m_dur else "",
                    badge=_clean_text(m_badge.group(1), max_len=12) if m_badge else "",
                    preview=full_prev,
                )
            )
        return cards

    def parse_catalog_js(
        self,
        payload: Any,
        *,
        base_url: str = "",
        page: int = 1,
    ) -> VhubCatalogPage | None:
        del base_url
        cards = vhub_missav.parse_cards_js(payload if isinstance(payload, str) else None)
        if not cards:
            return None
        page_obj = self._cards_to_page(cards, page=page)
        return page_obj if page_obj.items else None

    def parse_catalog_html(self, html: str, *, base_url: str = "", page: int = 1) -> VhubCatalogPage:
        doc = str(html or "")
        cards = vhub_missav.parse_cards_html(doc)
        if not cards:
            cards = self._parse_fallback_cards_html(doc, base_url=base_url)
        return self._cards_to_page(cards, page=page, html_hint=doc)

    def _extract_evolved_stream_fallback(self, doc: str, *, referer: str) -> VhubStreamResult | None:
        """Fallback extractor for Surrit/Nineyu UUID template-literal & base64 HLS scripts."""
        allow_lb = bool(getattr(self, "_allow_loopback_for_tests", False))
        blobs = [*unpack_dean_edwards(doc), doc]
        candidates: list[VhubStreamCandidate] = []
        seen: set[str] = set()

        def _push(raw_url: str, label: str = "自适应 HLS", quality: str = "HD") -> None:
            resolved = normalize_relative_url(raw_url.replace("\\/", "/").strip(), referer)
            if not resolved or not is_direct_media_url(resolved) or is_blocked_ad_url(resolved):
                return
            try:
                safe = validate_vhub_url(resolved, allow_loopback_for_tests=allow_lb)
            except ValueError:
                return
            if safe not in seen:
                seen.add(safe)
                candidates.append(
                    VhubStreamCandidate(
                        url=safe,
                        label=label,
                        quality=quality,
                        is_hls=is_hls_url(safe),
                    )
                )

        for blob in blobs:
            # 1. atob("...") base64 stream URLs
            for m_b64 in _ATOB_CALL_RE.finditer(blob):
                try:
                    decoded = base64.b64decode(m_b64.group(2)).decode("utf-8", errors="ignore").strip()
                except Exception:  # noqa: BLE001
                    decoded = ""
                if decoded and (".m3u8" in decoded.lower() or ".mp4" in decoded.lower()):
                    _push(decoded)

            # 2. JSON-LD contentUrl
            for m_ld in _JSONLD_CONTENT_URL_RE.finditer(blob):
                _push(m_ld.group(1))

            # 3. Template-literal / concatenated Surrit or Nineyu UUID playlist construction
            m_host = _SURRIT_HOST_RE.search(blob)
            if m_host:
                host = m_host.group(1).lower()
                if host in ("surrit.com", "nineyu.com"):
                    cdn_host = f"c.{host}" if host == "surrit.com" else host
                elif not host.startswith("d."):
                    cdn_host = host
                else:
                    cdn_host = "c.surrit.com"
                for m_uuid in _UUID_RE.finditer(blob):
                    uuid_val = m_uuid.group(1).lower()
                    _push(f"https://{cdn_host}/{uuid_val}/playlist.m3u8", "自适应 HLS", "HD")

        if not candidates:
            return None
        primary = candidates[0]
        return VhubStreamResult(
            url=primary.url,
            headers=self.stream_headers(primary.url, referer_url=referer),
            is_hls=primary.is_hls,
            candidates=tuple(candidates),
        )

    def parse_stream_html(self, html: str, item: VhubVideoItem) -> VhubStreamResult | None:
        doc = str(html or "")
        challenge = detect_challenge_kind(doc)
        if challenge is not None:
            raise VhubChallengeError(
                f"MissAV 需要站点验证（{challenge}）",
                url=item.url or self.active_base,
                kind=challenge,
            )

        referer = item.url or f"{self.active_base}/"
        headers = self.stream_headers("", referer_url=referer)
        result = extract_static_streams(
            doc,
            base_url=referer,
            default_headers=headers,
            allow_loopback_for_tests=bool(getattr(self, "_allow_loopback_for_tests", False)),
        )
        if result is None:
            result = self._extract_evolved_stream_fallback(doc, referer=referer)
        if result is None:
            return None
        final_headers = self.stream_headers(result.url, referer_url=referer)
        return replace(
            result,
            headers=final_headers,
            preview_url=result.preview_url or item.preview_url,
            title=item.title or result.title,
            code=item.code or result.code or extract_av_code(item.title or item.url),
        )

    def resolve_stream_static(
        self,
        item: VhubVideoItem,
        *,
        session: Any = None,
        cookies: dict[str, str] | None = None,
        stop: Callable[[], bool] | None = None,
    ) -> VhubStreamResult | None:
        """Tier-1 static stream resolution with full candidate mirror failover."""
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
        origin = matched or self.active_base or DEFAULT_MIRRORS[0]
        return {
            "User-Agent": DEFAULT_DESKTOP_UA,
            "Accept": "image/avif,image/webp,image/*;q=0.8,*/*;q=0.8",
            "Referer": f"{origin.rstrip('/')}/",
            "Origin": origin.rstrip("/"),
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


def create_adapter() -> MissAvAdapter:
    """Factory returning a fresh :class:`MissAvAdapter` instance."""
    return MissAvAdapter()


__all__ = [
    "CANDIDATE_MIRRORS",
    "DEFAULT_MIRRORS",
    "FALLBACK_MIRRORS",
    "MissAvAdapter",
    "create_adapter",
]
