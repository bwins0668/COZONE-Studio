"""VJAV site adapter for 聚合视频 (vhub).

100% Tier-1 REST JSON & Lite-compatible (zero ``PySide6`` / ``QtWebEngine`` /
``bs4`` / ``lxml`` dependencies):
  * Catalog & search via VJAV's public JSON v2 API
    (``/api/json/videos2/86400/str/{sort}/24/{filter}.{page}.{period}.json`` and
    ``/api/json/videos2/259200/str/relevance/24/search..{page}.json?s={query}``).
  * Static stream resolution via ``/api/videofile.php?video_id={id}&lifetime=8640000``
    with Cyrillic-homoglyph Base64 decoding (:func:`decode_tubecorporate_url`),
    yielding multi-quality direct MP4 streams sorted highest quality first.
"""
from __future__ import annotations

import base64
from collections.abc import Callable
from html import unescape as html_unescape
import json
import re
from typing import Any
from urllib.parse import quote_plus, urlsplit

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
    is_compliant_vhub_text,
    is_direct_media_url,
    is_hls_url,
    normalize_relative_url,
    validate_vhub_url,
)
from ..vhub_resolver import extract_static_streams, is_blocked_ad_url

VJAV_BASE = "https://vjav.com"
DEFAULT_PER_PAGE = 24

VJAV_CATEGORIES: tuple[VhubCategory, ...] = (
    VhubCategory("latest", "最新更新", "latest-updates|.."),
    VhubCategory("top-rated", "高分精选", "top-rated|.."),
    VhubCategory("most-popular", "热门排行", "most-popular|.."),
    VhubCategory("japanese", "日系精选", "latest-updates|categories.japanese"),
    VhubCategory("hd", "高清专区", "latest-updates|categories.hd"),
    VhubCategory("longest", "长片精选", "longest|.."),
)

_CATEGORY_MAP: dict[str, VhubCategory] = {cat.key: cat for cat in VJAV_CATEGORIES}

_CYRILLIC_B64_TRANS = str.maketrans(
    "\u0410\u0412\u0421\u0415\u041c\u0422\u0430\u0432\u0441\u0435\u043c\u0442~,",
    "ABCEMTabcemt=/",
)
_B64_CLEAN_RE = re.compile(r"[^A-Za-z0-9+/=]")
_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_VIDEO_ID_URL_RE = re.compile(r"/videos/(\d+)(?:/|$)", re.IGNORECASE)
_DURATION_MMSS_RE = re.compile(r"^\d{1,3}:\d{2}(?::\d{2})?$")


def _clean_text(raw: Any, *, max_len: int = 200) -> str:
    txt = html_unescape(_TAG_STRIP_RE.sub("", str(raw or ""))).strip()
    return _WS_RE.sub(" ", txt)[:max_len]


def _format_duration(raw: Any) -> str:
    txt = str(raw or "").strip()
    if not txt or txt in ("0", "0:00", "00:00"):
        return ""
    if _DURATION_MMSS_RE.match(txt):
        parts = txt.split(":")
        if len(parts) == 3 and parts[0] in ("0", "00"):
            return f"{int(parts[1])}:{parts[2]}"
        return txt
    if txt.isdigit():
        secs = int(txt)
        if secs <= 0:
            return ""
        h, rem = divmod(secs, 3600)
        m, s = divmod(rem, 60)
        return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"
    return txt[:16]


def decode_tubecorporate_url(encoded: str) -> str:
    """Decode TubeCorporate's Cyrillic-homoglyph Base64 ``video_url`` token."""
    raw = str(encoded or "").strip()
    if not raw:
        return ""
    if raw.startswith(("http://", "https://", "/")):
        return raw
    translated = raw.translate(_CYRILLIC_B64_TRANS).replace("-", "+").replace("_", "/")
    cleaned = _B64_CLEAN_RE.sub("", translated)
    if not cleaned:
        return ""
    pad = (-len(cleaned)) % 4
    if pad:
        cleaned = cleaned + ("=" * pad)
    try:
        decoded = base64.b64decode(cleaned).decode("utf-8", errors="ignore").strip()
    except Exception:  # noqa: BLE001
        return ""
    if decoded.startswith(("http://", "https://", "/")):
        return decoded
    return ""


def _classify_format_quality(fmt: str, url: str) -> tuple[int, str, str]:
    low = f"{fmt} {url}".lower()
    hls = is_hls_url(url)
    suffix = "HLS" if hls else "MP4"
    if any(k in low for k in ("_4k", "2160p", "uhd")):
        return (2160, f"4K {suffix}", "4K")
    if any(k in low for k in ("1440p", "_2k", "qhd")):
        return (1440, f"1440p {suffix}", "1440P")
    if any(k in low for k in ("_fhd", "1080p", "_1080")):
        return (1080, f"1080p {suffix}", "1080P")
    if any(k in low for k in ("_hd", "720p", "_720")):
        return (720, f"720p {suffix}", "720P")
    if any(k in low for k in ("_hq", "480p", "_480")):
        return (480, f"480p {suffix}", "480P")
    if any(k in low for k in ("_lq", "360p", "_360", "240p")):
        return (360, f"360p {suffix}", "360P")
    return (600, f"高清 {suffix}", "HD")


def _extract_badge(row: dict[str, Any]) -> str:
    if str(row.get("is_vr") or "") in ("1", "true", "True"):
        return "VR"
    dims = str(row.get("file_dimensions") or "").lower()
    if "2160" in dims or "3840" in dims:
        return "4K"
    if "1080" in dims:
        return "1080P"
    if "720" in dims:
        return "HD"
    props = row.get("props")
    if isinstance(props, dict) and str(props.get("hd") or "") == "1":
        return "HD"
    return ""


def parse_videofile_json(
    payload: list[Any] | dict[str, Any] | str,
    item: VhubVideoItem | None = None,
    *,
    base_url: str = VJAV_BASE,
    headers: dict[str, str] | None = None,
    allow_loopback_for_tests: bool = False,
) -> VhubStreamResult | None:
    """Parse ``/api/videofile.php`` JSON array and decode stream URLs."""
    if isinstance(payload, str):
        text = payload.lstrip("\ufeff").strip()
        if not text:
            return None
        try:
            data = json.loads(text)
        except ValueError:
            return None
    elif isinstance(payload, (list, dict)):
        data = payload
    else:
        return None

    rows: list[Any]
    if isinstance(data, list):
        rows = data
    elif isinstance(data, dict):
        nested = data.get("formats") or data.get("items") or data.get("videos")
        rows = nested if isinstance(nested, list) else [data]
    else:
        return None

    root = str(base_url or VJAV_BASE).strip().rstrip("/") or VJAV_BASE
    scored: dict[str, tuple[tuple[int, int, int], VhubStreamCandidate]] = {}

    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_enc = str(row.get("video_url") or row.get("url") or "").strip()
        decoded = decode_tubecorporate_url(raw_enc)
        if not decoded:
            continue
        resolved = normalize_relative_url(decoded, root)
        if not resolved or not is_direct_media_url(resolved) or is_blocked_ad_url(resolved):
            continue
        try:
            safe_url = validate_vhub_url(resolved, allow_loopback_for_tests=allow_loopback_for_tests)
        except ValueError:
            continue

        fmt = str(row.get("format") or "").strip()
        height, label, quality = _classify_format_quality(fmt, safe_url)
        cand_hls = is_hls_url(safe_url)
        is_def = 1 if str(row.get("is_default") or "") in ("1", "true", "True") else 0
        rank_key = (height, 1 if cand_hls else 0, is_def)
        cand = VhubStreamCandidate(
            url=safe_url,
            label=label,
            quality=quality,
            is_hls=cand_hls,
        )
        prev = scored.get(safe_url)
        if prev is None or rank_key > prev[0]:
            scored[safe_url] = (rank_key, cand)

    if not scored:
        return None

    ordered = [cand for _rank, cand in sorted(scored.values(), key=lambda kv: kv[0], reverse=True)]
    primary = ordered[0]
    stream_hdrs = dict(headers) if headers is not None else {"User-Agent": DEFAULT_DESKTOP_UA}
    title = item.title if item is not None else ""
    code = (item.code or extract_av_code(item.title)) if item is not None else ""
    preview_url = item.preview_url if item is not None else ""

    return VhubStreamResult(
        url=primary.url,
        headers=stream_hdrs,
        is_hls=primary.is_hls,
        subtitles=(),
        preview_url=preview_url,
        candidates=tuple(ordered),
        title=title,
        code=code,
    )


class VJavAdapter(VhubSiteAdapter):
    """VJAV public REST JSON catalog & Cyrillic-Base64 MP4 stream adapter (Lite-safe)."""

    key: str = "vjav"
    title: str = "VJAV"
    mirrors: tuple[str, ...] = (VJAV_BASE,)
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
        return list(VJAV_CATEGORIES)

    def build_list_url(self, category: str = "", page: int = 1, base: str | None = None) -> str:
        root = (base or self.active_base or VJAV_BASE).rstrip("/")
        pg = max(1, int(page or 1))
        cat_key = str(category or "").strip()
        spec = _CATEGORY_MAP.get(cat_key, VJAV_CATEGORIES[0]).path_or_tid
        sort_part, _, filter_part = spec.partition("|")
        sort_slug = sort_part or "latest-updates"
        flt = filter_part or ".."
        if flt == "..":
            return f"{root}/api/json/videos2/86400/str/{sort_slug}/{DEFAULT_PER_PAGE}/..{pg}.json"
        return f"{root}/api/json/videos2/86400/str/{sort_slug}/{DEFAULT_PER_PAGE}/{flt}.{pg}.all.json"

    def build_search_url(self, query: str, page: int = 1, base: str | None = None) -> str:
        root = (base or self.active_base or VJAV_BASE).rstrip("/")
        pg = max(1, int(page or 1))
        cleaned = _WS_RE.sub(" ", str(query or "").strip())
        if not cleaned:
            return self.build_list_url(VJAV_CATEGORIES[0].key, page=pg, base=root)
        encoded = quote_plus(cleaned)
        return f"{root}/api/json/videos2/259200/str/relevance/{DEFAULT_PER_PAGE}/search..{pg}.json?s={encoded}"

    def build_videofile_url(self, video_id: str, *, base: str | None = None) -> str:
        root = (base or self.active_base or VJAV_BASE).rstrip("/")
        vid = str(video_id or "").strip()
        return f"{root}/api/videofile.php?video_id={vid}&lifetime=8640000"

    def parse_catalog_json(
        self,
        payload: dict[str, Any] | str,
        *,
        base_url: str = "",
        page: int = 1,
    ) -> VhubCatalogPage:
        pg = max(1, int(page or 1))
        sp = urlsplit(str(base_url or self.active_base or VJAV_BASE).strip())
        origin = f"{sp.scheme}://{sp.netloc}" if (sp.scheme and sp.netloc) else self.active_base
        allow_lb = bool(getattr(self, "_allow_loopback_for_tests", False))

        if isinstance(payload, str):
            doc = payload.lstrip("\ufeff").strip()
            if not doc:
                return VhubCatalogPage(
                    site_key=self.key,
                    items=(),
                    page=pg,
                    has_next=False,
                    categories=tuple(self.categories()),
                )
            try:
                data = json.loads(doc)
            except ValueError as exc:
                challenge = detect_challenge_kind(doc)
                if challenge is not None:
                    raise VhubChallengeError(
                        f"{self.title} 需要站点验证（{challenge}）",
                        url=origin,
                        kind=challenge,
                    ) from exc
                raise ValueError(f"{self.title} 目录 JSON 解析失败") from exc
        elif isinstance(payload, dict):
            data = payload
        else:
            raise ValueError(f"{self.title} 目录响应格式无效")

        if not isinstance(data, dict):
            raise ValueError(f"{self.title} 目录响应不是 JSON 对象")

        raw_videos = data.get("videos")
        if not isinstance(raw_videos, list):
            raw_videos = []

        items: list[VhubVideoItem] = []
        seen_ids: set[str] = set()

        for row in raw_videos:
            if not isinstance(row, dict):
                continue
            if str(row.get("is_private") or "0") in ("1", "true", "True"):
                continue

            video_id = str(row.get("video_id") or "").strip()
            if not video_id or not video_id.isdigit() or video_id in seen_ids:
                continue

            title = _clean_text(row.get("title") or row.get("title_jp") or "")
            if not title or not is_compliant_vhub_text(title):
                continue

            slug = str(row.get("dir") or video_id).strip().strip("/") or video_id
            detail_raw = f"{origin}/videos/{video_id}/{slug}/"
            cover_raw = normalize_relative_url(str(row.get("scr") or "").strip(), origin)
            if not cover_raw or is_blocked_ad_url(detail_raw) or is_blocked_ad_url(cover_raw):
                continue

            try:
                safe_url = validate_vhub_url(detail_raw, allow_loopback_for_tests=allow_lb)
                safe_cover = validate_vhub_url(cover_raw, allow_loopback_for_tests=allow_lb)
            except ValueError:
                continue

            preview_url = ""
            raw_pv = str(row.get("pv") or "").strip()
            if raw_pv:
                cand_pv = normalize_relative_url(raw_pv, origin)
                if cand_pv and is_direct_media_url(cand_pv) and not is_blocked_ad_url(cand_pv):
                    try:
                        preview_url = validate_vhub_url(cand_pv, allow_loopback_for_tests=allow_lb)
                    except ValueError:
                        preview_url = ""

            seen_ids.add(video_id)
            cov_hdrs = tuple(self.cover_headers(safe_cover).items())
            items.append(
                VhubVideoItem(
                    site_key=self.key,
                    video_id=video_id,
                    title=title,
                    url=safe_url,
                    cover_url=safe_cover,
                    duration=_format_duration(row.get("duration")),
                    badge=_extract_badge(row),
                    code=extract_av_code(f"{title} {slug}"),
                    preview_url=preview_url,
                    cover_headers=cov_hdrs,
                )
            )

        try:
            total_count = int(data.get("total_count") or 0)
        except (TypeError, ValueError):
            total_count = 0

        if total_count > 0:
            has_next = (pg * DEFAULT_PER_PAGE) < total_count and len(items) > 0
        else:
            has_next = len(raw_videos) >= DEFAULT_PER_PAGE

        return VhubCatalogPage(
            site_key=self.key,
            items=tuple(items),
            page=pg,
            has_next=has_next,
            categories=tuple(self.categories()),
        )

    def parse_catalog_html(self, html: str, *, base_url: str = "", page: int = 1) -> VhubCatalogPage:
        return self.parse_catalog_json(html, base_url=base_url, page=page)

    def parse_stream_html(self, html: str, item: VhubVideoItem) -> VhubStreamResult | None:
        doc = str(html or "").strip()
        if not doc:
            return None
        allow_lb = bool(getattr(self, "_allow_loopback_for_tests", False))
        ref = item.url or f"{self.active_base}/"

        if doc.startswith(("[", "{")):
            parsed = parse_videofile_json(
                doc,
                item,
                base_url=self.active_base,
                headers=self.stream_headers("", referer_url=ref),
                allow_loopback_for_tests=allow_lb,
            )
            if parsed is not None:
                return parsed

        challenge = detect_challenge_kind(doc)
        if challenge is not None:
            raise VhubChallengeError(
                f"{self.title} 需要站点验证（{challenge}）",
                url=ref,
                kind=challenge,
            )

        res = extract_static_streams(
            doc,
            base_url=ref,
            default_headers=self.stream_headers("", referer_url=ref),
            allow_loopback_for_tests=allow_lb,
        )
        if res is None:
            return None
        return VhubStreamResult(
            url=res.url,
            headers=self.stream_headers(res.url, referer_url=ref),
            is_hls=res.is_hls,
            subtitles=res.subtitles,
            preview_url=item.preview_url or res.preview_url,
            candidates=res.candidates,
            title=item.title or res.title,
            code=item.code or res.code,
        )

    def resolve_stream_static(
        self,
        item: VhubVideoItem,
        *,
        session: Any = None,
        cookies: dict[str, str] | None = None,
        stop: Callable[[], bool] | None = None,
    ) -> VhubStreamResult | None:
        if item.direct_play_url:
            return super().resolve_stream_static(item, session=session, cookies=cookies, stop=stop)

        vid = str(item.video_id or "").strip()
        if not vid.isdigit() and item.url:
            m = _VIDEO_ID_URL_RE.search(urlsplit(item.url).path)
            if m:
                vid = m.group(1)
        if not vid or not vid.isdigit():
            return None

        allow_lb = bool(getattr(self, "_allow_loopback_for_tests", False))
        bases = self._ordered_mirrors() or (self.active_base,)
        last_exc: Exception | None = None

        for base in bases:
            if stop is not None and stop():
                break
            referer = item.url or f"{base}/videos/{vid}/{vid}/"
            vf_url = self.build_videofile_url(vid, base=base)
            try:
                vf_text, _ = self._http_get_text(
                    vf_url,
                    session=session,
                    cookies=cookies,
                    stop=stop,
                    referer=referer,
                )
                res = parse_videofile_json(
                    vf_text,
                    item,
                    base_url=base,
                    headers=self.stream_headers("", referer_url=referer),
                    allow_loopback_for_tests=allow_lb,
                )
                if res is not None:
                    return res
            except VhubChallengeError:
                raise
            except Exception as exc:  # noqa: BLE001
                last_exc = exc

            if item.url:
                try:
                    html_text, _ = self._http_get_text(
                        item.url,
                        session=session,
                        cookies=cookies,
                        stop=stop,
                        referer=f"{base}/",
                    )
                    fallback = self.parse_stream_html(html_text, item)
                    if fallback is not None:
                        return fallback
                except VhubChallengeError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc

        if last_exc is not None:
            raise last_exc
        return None

    def cover_headers(self, cover_url: str) -> dict[str, str]:
        del cover_url
        return {
            "User-Agent": DEFAULT_DESKTOP_UA,
            "Accept": "image/webp,image/jpeg,image/png,image/*;q=0.8",
            "Referer": f"{self.active_base}/",
        }

    def stream_headers(self, stream_url: str, referer_url: str = "") -> dict[str, str]:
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


def create_adapter() -> VJavAdapter:
    """Return a default configured :class:`VJavAdapter` instance."""
    return VJavAdapter()


__all__ = [
    "VJAV_BASE",
    "VJAV_CATEGORIES",
    "VJavAdapter",
    "create_adapter",
    "decode_tubecorporate_url",
    "parse_videofile_json",
]
