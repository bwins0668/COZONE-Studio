"""Eporner site adapter for 聚合视频 (vhub).

100% Lite-compatible (``requires_webengine_catalog=False``,
``requires_webengine_stream=False``):

* Catalog & search via the official public REST JSON v2 API
  ``/api/v2/video/search/?per_page=24&page={page}&thumbsize=big&...&format=json``
  with 16:9 covers (640x360), duration, and HD/4K badges.
* Static stream resolution via detail HTML ``EP.video.player.vid`` + 32-hex
  ``EP.video.player.hash`` -> four 8-hex chunks converted to base36 ->
  ``/xhr/video/{vid}?hash={b36_hash}&domain=www.eporner.com&fallback=false&embed=false&supportedFormats=hls,mp4``
  yielding adaptive HLS (``master.m3u8``) + multi-quality MP4 candidates.

Pure Python stdlib + lazy ``requests`` only (zero ``bs4``/``lxml``, zero
top-level ``QtWebEngine`` imports).
"""
from __future__ import annotations

from collections.abc import Callable
from html import unescape as html_unescape
import json
import re
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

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
    is_hls_url,
    normalize_relative_url,
    validate_vhub_url,
)
from ..vhub_resolver import is_blocked_ad_url

DEFAULT_BASE = "https://www.eporner.com"
DEFAULT_DOMAIN = "www.eporner.com"
DEFAULT_PER_PAGE = 24
DEFAULT_THUMBSIZE = "big"

_BASE36_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyz"

#: Built-in Eporner browse tabs verified against ``/api/v2/video/search/``.
EPORNER_CATEGORIES: tuple[VhubCategory, ...] = (
    VhubCategory("top-weekly", "本周热门", "order=top-weekly"),
    VhubCategory("latest", "最新上传", "order=latest"),
    VhubCategory("top-rated", "最高评分", "order=top-rated"),
    VhubCategory("most-popular", "最多播放", "order=most-popular"),
    VhubCategory("japanese", "日系专区", "query=japanese&order=top-weekly"),
    VhubCategory("4k", "4K 超清", "query=4k&order=top-weekly"),
)

_CATEGORY_MAP: dict[str, VhubCategory] = {cat.key: cat for cat in EPORNER_CATEGORIES}
_EXTRA_ORDERS: frozenset[str] = frozenset({"top-monthly", "longest", "shortest"})

_HEX32_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_PLAYER_VID_RE = re.compile(
    r"""EP\.video\.player\.vid\s*=\s*(['"])([A-Za-z0-9_-]{4,32})\1""",
    re.IGNORECASE,
)
_PLAYER_HASH_RE = re.compile(
    r"""EP\.video\.player\.hash\s*=\s*(['"])([0-9a-fA-F]{32})\1""",
    re.IGNORECASE,
)
_FALLBACK_VID_RE = re.compile(
    r"""(?<![A-Za-z0-9_.])(?:(?:var|let|const)\s+)?vid\s*[:=]\s*(['"])([A-Za-z0-9_-]{6,32})\1""",
)
_FALLBACK_HASH_RE = re.compile(
    r"""(?<![A-Za-z0-9_.])(?:(?:var|let|const)\s+)?hash\s*[:=]\s*(['"])([0-9a-fA-F]{32})\1""",
)

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_BADGE_4K_RE = re.compile(r"(?:^|[\s,|/\[\]()_\-])(?:4k|2160p|uhd)(?:$|[\s,|/\[\]()_\-])", re.IGNORECASE)
_BADGE_HD_RE = re.compile(
    r"(?:^|[\s,|/\[\]()_\-])(?:1440p|1080p|720p|full\s*hd|fhd|hd|60fps)(?:$|[\s,|/\[\]()_\-])",
    re.IGNORECASE,
)
_RES_HEIGHT_RE = re.compile(r"(\d{3,4})p\b", re.IGNORECASE)
_FPS60_RE = re.compile(r"(?:\(60\)|60\s*fps)", re.IGNORECASE)


def _clean_text(value: Any, *, max_len: int = 200) -> str:
    txt = html_unescape(_HTML_TAG_RE.sub("", str(value or ""))).strip()
    txt = _WS_RE.sub(" ", txt)
    return txt[:max_len]


def _encode_base36(num: int) -> str:
    if num < 0:
        raise ValueError("base36 输入不能为负数")
    if num == 0:
        return "0"
    digits: list[str] = []
    n = num
    while n > 0:
        n, rem = divmod(n, 36)
        digits.append(_BASE36_ALPHABET[rem])
    return "".join(reversed(digits))


def compute_xhr_hash(raw_hash: str) -> str:
    """Convert Eporner's 32-hex ``EP.video.player.hash`` into the XHR base36 token.

    Splits the 32-character hexadecimal hash into four 8-hex-digit chunks and
    concatenates each chunk's unsigned base-36 representation (matching JS
    ``parseInt(chunk, 16).toString(36)``).
    """
    cleaned = str(raw_hash or "").strip()
    if not _HEX32_RE.fullmatch(cleaned):
        raise ValueError(f"无效的 Eporner 32 位十六进制哈希：{raw_hash!r}")
    return "".join(_encode_base36(int(cleaned[i : i + 8], 16)) for i in range(0, 32, 8))


def extract_xhr_params(detail_html: str) -> tuple[str, str] | None:
    """Extract ``(vid, raw_hex_hash)`` from Eporner detail or embed HTML."""
    doc = str(detail_html or "")
    if not doc.strip():
        return None
    m_vid = _PLAYER_VID_RE.search(doc) or _FALLBACK_VID_RE.search(doc)
    m_hash = _PLAYER_HASH_RE.search(doc) or _FALLBACK_HASH_RE.search(doc)
    if not (m_vid and m_hash):
        return None
    vid = m_vid.group(2).strip()
    raw_hash = m_hash.group(2).strip().lower()
    if not vid or not _HEX32_RE.fullmatch(raw_hash):
        return None
    return vid, raw_hash


def _resolve_xhr_domain(base: str, domain: str | None = None) -> str:
    if domain and str(domain).strip():
        return str(domain).strip()
    host = (urlsplit(str(base or DEFAULT_BASE)).hostname or "").strip().lower()
    if not host or host == "localhost" or host.endswith(".localhost") or host.startswith("127.") or ":" in host:
        return DEFAULT_DOMAIN
    return host


def build_xhr_url(
    vid: str,
    b36_hash: str,
    *,
    base: str = DEFAULT_BASE,
    domain: str | None = None,
) -> str:
    """Build the Eporner ``/xhr/video/{vid}`` stream metadata endpoint URL."""
    clean_vid = str(vid or "").strip()
    clean_hash = str(b36_hash or "").strip()
    if not clean_vid or not clean_hash:
        raise ValueError("vid 与 hash 均不能为空")
    root = str(base or DEFAULT_BASE).strip().rstrip("/")
    dom = _resolve_xhr_domain(root, domain)
    query = urlencode(
        [
            ("hash", clean_hash),
            ("domain", dom),
            ("fallback", "false"),
            ("embed", "false"),
            ("supportedFormats", "hls,mp4"),
        ],
        safe=",",
    )
    return f"{root}/xhr/video/{quote(clean_vid, safe='')}?{query}"


def _format_duration(length_min: Any, length_sec: Any) -> str:
    raw_min = _clean_text(length_min, max_len=24)
    if raw_min and raw_min not in ("0", "0:00", "00:00"):
        return raw_min
    try:
        secs = int(length_sec or 0)
    except (TypeError, ValueError):
        return ""
    if secs <= 0:
        return ""
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _pick_cover_url(row: dict[str, Any]) -> str:
    default_thumb = row.get("default_thumb")
    if isinstance(default_thumb, dict):
        src = str(default_thumb.get("src") or "").strip()
        if src:
            return src
    thumbs = row.get("thumbs")
    if isinstance(thumbs, list) and thumbs:
        best_src = ""
        best_score = (-1, -1, -1)
        for th in thumbs:
            if not isinstance(th, dict):
                continue
            src = str(th.get("src") or "").strip()
            if not src:
                continue
            is_big = 1 if str(th.get("size") or "").lower() == "big" else 0
            try:
                w = int(th.get("width") or 0)
                h = int(th.get("height") or 0)
            except (TypeError, ValueError):
                w, h = 0, 0
            is_landscape = 1 if (w > 0 and h > 0 and w >= h) else 0
            score = (is_big, is_landscape, w * h)
            if score > best_score:
                best_score = score
                best_src = src
        if best_src:
            return best_src
    return ""


def _infer_catalog_badge(row: dict[str, Any], title: str) -> str:
    keywords = str(row.get("keywords") or "")
    combined = f"{title} {keywords}"
    if _BADGE_4K_RE.search(combined):
        return "4K"
    if _BADGE_HD_RE.search(combined):
        return "HD"
    try:
        rate = float(row.get("rate") or 0.0)
    except (TypeError, ValueError):
        rate = 0.0
    if rate >= 4.0:
        return "HD"
    return ""


def parse_catalog_json(
    payload: dict[str, Any] | str,
    *,
    base_url: str = DEFAULT_BASE,
    page: int | None = None,
    site_key: str = "eporner",
    categories: tuple[VhubCategory, ...] = EPORNER_CATEGORIES,
    cover_headers: dict[str, str] | None = None,
    allow_loopback_for_tests: bool = False,
) -> VhubCatalogPage:
    """Parse an Eporner ``/api/v2/video/search/`` JSON payload into :class:`VhubCatalogPage`."""
    if isinstance(payload, str):
        text = payload.lstrip("\ufeff").strip()
        if not text:
            return VhubCatalogPage(
                site_key=site_key,
                items=(),
                page=max(1, int(page or 1)),
                has_next=False,
                categories=tuple(categories),
            )
        data = json.loads(text)
    elif isinstance(payload, dict):
        data = payload
    else:
        raise ValueError("Eporner 目录响应不是 JSON 对象")

    if not isinstance(data, dict):
        raise ValueError("Eporner 目录响应不是 JSON 对象")

    if page is not None:
        pg_num = max(1, int(page or 1))
    else:
        try:
            pg_num = max(1, int(data.get("page") or 1))
        except (TypeError, ValueError):
            pg_num = 1

    root = str(base_url or DEFAULT_BASE).strip() or DEFAULT_BASE
    hdrs_dict = (
        dict(cover_headers)
        if cover_headers is not None
        else {
            "User-Agent": DEFAULT_DESKTOP_UA,
            "Accept": "image/avif,image/webp,image/*;q=0.8,*/*;q=0.8",
        }
    )
    cov_hdrs_tuple = tuple((str(k), str(v)) for k, v in hdrs_dict.items() if k and v is not None)

    items: list[VhubVideoItem] = []
    seen_ids: set[str] = set()
    raw_videos = data.get("videos")
    if isinstance(raw_videos, list):
        for row in raw_videos:
            if not isinstance(row, dict):
                continue
            vid = str(row.get("id") or "").strip()
            title = _clean_text(row.get("title") or "", max_len=200)
            raw_url = str(row.get("url") or "").strip()
            if not raw_url and vid:
                raw_url = f"{root.rstrip('/')}/video-{vid}/"
            if not raw_url:
                continue
            full_url = normalize_relative_url(raw_url, root)
            if not full_url or is_blocked_ad_url(full_url):
                continue
            try:
                safe_url = validate_vhub_url(full_url, allow_loopback_for_tests=allow_loopback_for_tests)
            except ValueError:
                continue

            dedup_key = vid or safe_url
            if dedup_key in seen_ids:
                continue
            seen_ids.add(dedup_key)

            raw_cover = _pick_cover_url(row)
            cover_url = ""
            if raw_cover:
                norm_cover = normalize_relative_url(raw_cover, root)
                if norm_cover and not is_blocked_ad_url(norm_cover):
                    try:
                        cover_url = validate_vhub_url(norm_cover, allow_loopback_for_tests=allow_loopback_for_tests)
                    except ValueError:
                        cover_url = ""

            final_title = title or vid or safe_url.rstrip("/").rsplit("/", 1)[-1]
            items.append(
                VhubVideoItem(
                    site_key=site_key,
                    video_id=vid or final_title,
                    title=final_title,
                    url=safe_url,
                    cover_url=cover_url,
                    duration=_format_duration(row.get("length_min"), row.get("length_sec")),
                    badge=_infer_catalog_badge(row, final_title),
                    code=extract_av_code(final_title),
                    preview_url="",
                    cover_headers=cov_hdrs_tuple if cover_url else (),
                )
            )

    try:
        total_pages = int(data.get("total_pages") or 0)
    except (TypeError, ValueError):
        total_pages = 0
    try:
        total_count = int(data.get("total_count") or 0)
    except (TypeError, ValueError):
        total_count = 0
    try:
        per_page = int(data.get("per_page") or DEFAULT_PER_PAGE)
    except (TypeError, ValueError):
        per_page = DEFAULT_PER_PAGE

    if not items:
        has_next = False
    elif total_pages > 0:
        has_next = pg_num < total_pages
    elif total_count > 0 and per_page > 0:
        has_next = pg_num * per_page < total_count
    else:
        has_next = len(items) >= max(1, per_page)

    return VhubCatalogPage(
        site_key=site_key,
        items=tuple(items),
        page=pg_num,
        has_next=has_next,
        categories=tuple(categories),
    )


def _extract_height(label_text: str, url: str) -> int:
    for blob in (label_text, url):
        m = _RES_HEIGHT_RE.search(blob)
        if m:
            try:
                return int(m.group(1))
            except ValueError:
                continue
    if re.search(r"\b4k\b|\buhd\b", f"{label_text} {url}", re.IGNORECASE):
        return 2160
    return 0


def _quality_code_from_height(height: int) -> str:
    if height >= 2160:
        return "4K"
    if height >= 1440:
        return "1440P"
    if height >= 1080:
        return "1080P"
    if height >= 720:
        return "720P"
    if height >= 480:
        return "480P"
    if height >= 360:
        return "360P"
    if height >= 240:
        return "240P"
    return "HD"


def _candidate_label(height: int, *, codec_tag: str, is_60fps: bool, fallback: str) -> str:
    q = _quality_code_from_height(height) if height > 0 else ""
    if q:
        fps_part = " 60fps" if is_60fps else ""
        return f"{q}{fps_part} {codec_tag}".strip()
    clean_fb = _clean_text(fallback, max_len=24)
    return clean_fb or f"{codec_tag} 高清"


def parse_xhr_json(
    payload: dict[str, Any] | str,
    item: VhubVideoItem | None = None,
    *,
    base_url: str = DEFAULT_BASE,
    headers: dict[str, str] | None = None,
    allow_loopback_for_tests: bool = False,
) -> VhubStreamResult | None:
    """Parse an Eporner ``/xhr/video/{vid}`` JSON payload into :class:`VhubStreamResult`.

    Extracts adaptive HLS (``sources.hls``) and multi-quality MP4
    (``sources.mp4``, plus optional ``sources.av1`` fallback) candidates sorted
    from highest quality down, skipping seekbar thumbnail ``tiles.vtt``, DASH
    manifests, ads, and forbidden/SSRF URLs.
    """
    if isinstance(payload, str):
        text = payload.lstrip("\ufeff").strip()
        if not text:
            return None
        try:
            data = json.loads(text)
        except ValueError:
            return None
    elif isinstance(payload, dict):
        data = payload
    else:
        return None

    if not isinstance(data, dict):
        return None
    if data.get("available") is False:
        return None

    sources = data.get("sources")
    if not isinstance(sources, dict):
        return None

    root = str(base_url or DEFAULT_BASE).strip() or DEFAULT_BASE
    scored: dict[str, tuple[tuple[int, int, int], VhubStreamCandidate]] = {}

    def _register(
        raw_src: str,
        *,
        priority: tuple[int, int, int],
        label: str,
        quality: str,
        hls_flag: bool,
    ) -> None:
        cleaned = str(raw_src or "").strip()
        if not cleaned or cleaned.startswith(("blob:", "data:", "javascript:")):
            return
        resolved = normalize_relative_url(cleaned, root)
        if not resolved or is_blocked_ad_url(resolved):
            return
        try:
            safe_url = validate_vhub_url(resolved, allow_loopback_for_tests=allow_loopback_for_tests)
        except ValueError:
            return
        cand = VhubStreamCandidate(
            url=safe_url,
            label=label,
            quality=quality,
            is_hls=hls_flag,
        )
        prev = scored.get(safe_url)
        if prev is None or priority > prev[0]:
            scored[safe_url] = (priority, cand)

    # 1. Adaptive / variant HLS streams (highest priority)
    hls_map = sources.get("hls")
    if isinstance(hls_map, dict):
        for key, info in hls_map.items():
            raw_src = str(info.get("src") or "") if isinstance(info, dict) else str(info or "")
            if not raw_src:
                continue
            key_str = str(key or "").strip()
            low_key = key_str.lower()
            is_master = low_key == "auto" or "master.m3u8" in raw_src.lower() or "playlist.m3u8" in raw_src.lower()
            if is_master:
                _register(
                    raw_src,
                    priority=(300, 9999, 0),
                    label="自适应 HLS",
                    quality="HD",
                    hls_flag=True,
                )
            else:
                label_short = str(info.get("labelShort") or "") if isinstance(info, dict) else ""
                height = _extract_height(f"{key_str} {label_short}", raw_src)
                is_60 = bool(_FPS60_RE.search(f"{key_str} {label_short}"))
                _register(
                    raw_src,
                    priority=(280, height, 1 if is_60 else 0),
                    label=_candidate_label(height, codec_tag="HLS", is_60fps=is_60, fallback=label_short or key_str),
                    quality=_quality_code_from_height(height),
                    hls_flag=is_hls_url(raw_src) or True,
                )

    # 2. Multi-quality direct MP4 streams (H.264 preferred over AV1)
    for bucket_name, tier_rank, codec_tag in (("mp4", 200, "MP4"), ("av1", 100, "MP4 AV1")):
        mp4_map = sources.get(bucket_name)
        if not isinstance(mp4_map, dict):
            continue
        for key, info in mp4_map.items():
            raw_src = str(info.get("src") or "") if isinstance(info, dict) else str(info or "")
            if not raw_src:
                continue
            key_str = str(key or "").strip()
            label_short = str(info.get("labelShort") or "") if isinstance(info, dict) else ""
            height = _extract_height(f"{key_str} {label_short}", raw_src)
            is_60 = bool(_FPS60_RE.search(f"{key_str} {label_short}"))
            _register(
                raw_src,
                priority=(tier_rank, height, 1 if is_60 else 0),
                label=_candidate_label(height, codec_tag=codec_tag, is_60fps=is_60, fallback=label_short or key_str),
                quality=_quality_code_from_height(height),
                hls_flag=is_hls_url(raw_src),
            )

    if not scored:
        return None

    ordered = [cand for _prio, cand in sorted(scored.values(), key=lambda kv: kv[0], reverse=True)]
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


class EpornerAdapter(VhubSiteAdapter):
    """Eporner static JSON API v2 catalog + static base36-hash XHR stream adapter."""

    key: str = "eporner"
    title: str = "Eporner"
    mirrors: tuple[str, ...] = (DEFAULT_BASE,)
    requires_webengine_catalog: bool = False
    requires_webengine_stream: bool = False

    def __init__(
        self,
        *,
        mirrors: tuple[str, ...] | None = None,
        timeout: float = 10.0,
        allow_loopback_for_tests: bool = False,
    ) -> None:
        self.timeout = float(timeout)
        self._allow_loopback_for_tests = bool(allow_loopback_for_tests)
        if mirrors is not None:
            valid: list[str] = []
            for raw in mirrors:
                s = str(raw or "").strip()
                if not s:
                    continue
                safe = validate_vhub_url(s, allow_loopback_for_tests=self._allow_loopback_for_tests)
                if safe not in valid:
                    valid.append(safe)
            if not valid:
                raise ValueError("Eporner 站点地址不能为空")
            self.mirrors = tuple(valid)

    def categories(self) -> list[VhubCategory]:
        return list(EPORNER_CATEGORIES)

    def build_list_url(self, category: str = "", page: int = 1, base: str | None = None) -> str:
        root = str(base or self.active_base).strip().rstrip("/")
        pg = max(1, int(page or 1))
        cat_key = str(category or "").strip().lower()

        cat_entry = _CATEGORY_MAP.get(cat_key)
        if cat_entry is not None:
            extra_pairs = parse_qsl(cat_entry.path_or_tid, keep_blank_values=False)
        elif cat_key in _EXTRA_ORDERS:
            extra_pairs = [("order", cat_key)]
        else:
            extra_pairs = parse_qsl(EPORNER_CATEGORIES[0].path_or_tid, keep_blank_values=False)

        params: list[tuple[str, str]] = [
            ("per_page", str(DEFAULT_PER_PAGE)),
            ("page", str(pg)),
            ("thumbsize", DEFAULT_THUMBSIZE),
            *extra_pairs,
            ("format", "json"),
        ]
        return f"{root}/api/v2/video/search/?{urlencode(params)}"

    def build_search_url(self, query: str, page: int = 1, base: str | None = None) -> str:
        root = str(base or self.active_base).strip().rstrip("/")
        pg = max(1, int(page or 1))
        q = str(query or "").strip()
        params: list[tuple[str, str]] = [
            ("per_page", str(DEFAULT_PER_PAGE)),
            ("page", str(pg)),
            ("thumbsize", DEFAULT_THUMBSIZE),
        ]
        if q:
            params.append(("query", q))
        else:
            params.append(("order", "top-weekly"))
        params.append(("format", "json"))
        return f"{root}/api/v2/video/search/?{urlencode(params)}"

    def parse_catalog_json(
        self,
        payload: dict[str, Any] | str,
        *,
        base_url: str = "",
        page: int | None = None,
    ) -> VhubCatalogPage:
        return parse_catalog_json(
            payload,
            base_url=base_url or self.active_base,
            page=page,
            site_key=self.key,
            categories=EPORNER_CATEGORIES,
            cover_headers=self.cover_headers(""),
            allow_loopback_for_tests=self._allow_loopback_for_tests,
        )

    def parse_catalog_html(self, html: str, *, base_url: str = "", page: int = 1) -> VhubCatalogPage:
        return self.parse_catalog_json(html, base_url=base_url or self.active_base, page=page)

    def parse_xhr_json(
        self,
        payload: dict[str, Any] | str,
        item: VhubVideoItem | None = None,
        *,
        base_url: str = "",
        referer_url: str = "",
    ) -> VhubStreamResult | None:
        return parse_xhr_json(
            payload,
            item,
            base_url=base_url or self.active_base,
            headers=self.stream_headers("", referer_url=referer_url or (item.url if item else "")),
            allow_loopback_for_tests=self._allow_loopback_for_tests,
        )

    def parse_stream_html(self, html: str, item: VhubVideoItem) -> VhubStreamResult | None:
        doc = str(html or "")
        challenge = detect_challenge_kind(doc)
        if challenge is not None:
            raise VhubChallengeError(
                f"Eporner 需要站点验证（{challenge}）",
                url=item.url or self.active_base,
                kind=challenge,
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
        """Resolve HLS + MP4 candidates via detail HTML + base36-hashed ``/xhr/video/{vid}``."""
        if item.direct_play_url:
            return super().resolve_stream_static(item, session=session, cookies=cookies, stop=stop)

        detail_url = str(item.url or "").strip()
        if not detail_url:
            if item.video_id:
                detail_url = f"{self.active_base}/video-{quote(str(item.video_id).strip(), safe='')}/"
            else:
                return None

        detail_html, final_detail_url = self._http_get_text(
            detail_url,
            session=session,
            cookies=cookies,
            stop=stop,
            referer=f"{self.active_base}/",
        )
        params = extract_xhr_params(detail_html)
        if params is None:
            return None
        vid, raw_hash = params
        b36_hash = compute_xhr_hash(raw_hash)

        if stop is not None and stop():
            raise RuntimeError("已取消")

        resolved_ref = final_detail_url or detail_url
        sp = urlsplit(resolved_ref)
        origin_base = f"{sp.scheme}://{sp.netloc}" if (sp.scheme and sp.netloc) else self.active_base
        xhr_url = build_xhr_url(vid, b36_hash, base=origin_base)

        xhr_text, _final_xhr_url = self._http_get_text(
            xhr_url,
            session=session,
            cookies=cookies,
            stop=stop,
            referer=resolved_ref,
        )
        return self.parse_xhr_json(
            xhr_text,
            item,
            base_url=origin_base,
            referer_url=resolved_ref,
        )

    def cover_headers(self, cover_url: str) -> dict[str, str]:
        del cover_url
        return {
            "User-Agent": DEFAULT_DESKTOP_UA,
            "Accept": "image/avif,image/webp,image/*;q=0.8,*/*;q=0.8",
        }

    def stream_headers(self, stream_url: str, referer_url: str = "") -> dict[str, str]:
        del stream_url, referer_url
        return {"User-Agent": DEFAULT_DESKTOP_UA}


def create_adapter() -> EpornerAdapter:
    """Factory returning the built-in :class:`EpornerAdapter` instance."""
    return EpornerAdapter()


__all__ = [
    "DEFAULT_BASE",
    "DEFAULT_DOMAIN",
    "DEFAULT_PER_PAGE",
    "DEFAULT_THUMBSIZE",
    "EPORNER_CATEGORIES",
    "EpornerAdapter",
    "build_xhr_url",
    "compute_xhr_hash",
    "create_adapter",
    "extract_xhr_params",
    "parse_catalog_json",
    "parse_xhr_json",
]
