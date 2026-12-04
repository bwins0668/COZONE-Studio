"""TXXX site adapter for 聚合视频 (vhub).

100% Tier-1 REST JSON & Lite-compatible (zero ``PySide6`` / ``QtWebEngine`` /
``bs4`` / ``lxml`` dependencies):
  * Catalog & search via TXXX's public JSON v2 API
    (``/api/json/videos2/86400/str/{sort}/24/{filter}.{page}.{period}.json`` and
    ``/api/json/videos2/259200/str/relevance/24/search..{page}.json?s={query}``).
  * Static stream resolution via ``/api/videofile.php?video_id={id}&lifetime=8640000``
    with Cyrillic-homoglyph Base64 decoding (:func:`decode_tubecorporate_url`),
    yielding multi-quality direct MP4 streams sorted highest quality first.
"""
from __future__ import annotations

from typing import Any
from urllib.parse import quote_plus

from ..vhub_models import VhubCategory
from .vjav import (
    DEFAULT_PER_PAGE,
    VJavAdapter,
    decode_tubecorporate_url,
    parse_videofile_json as _vjav_parse_videofile_json,
)

TXXX_BASE = "https://txxx.com"

TXXX_CATEGORIES: tuple[VhubCategory, ...] = (
    VhubCategory("latest", "最新更新", "latest-updates|.."),
    VhubCategory("top-rated", "高分精选", "top-rated|.."),
    VhubCategory("most-popular", "热门排行", "most-popular|.."),
    VhubCategory("hd", "高清专区", "latest-updates|categories.hd"),
    VhubCategory("japanese", "日系专区", "latest-updates|categories.japanese"),
    VhubCategory("longest", "长片精选", "longest|.."),
)

_TXXX_CATEGORY_MAP: dict[str, VhubCategory] = {cat.key: cat for cat in TXXX_CATEGORIES}


def parse_videofile_json(
    payload: list[Any] | dict[str, Any] | str,
    item: Any = None,
    *,
    base_url: str = TXXX_BASE,
    headers: dict[str, str] | None = None,
    allow_loopback_for_tests: bool = False,
):
    """Parse ``txxx.com/api/videofile.php`` JSON array into :class:`VhubStreamResult`."""
    return _vjav_parse_videofile_json(
        payload,
        item,
        base_url=base_url,
        headers=headers,
        allow_loopback_for_tests=allow_loopback_for_tests,
    )


class TxxxAdapter(VJavAdapter):
    """TXXX public REST JSON catalog & Cyrillic-Base64 MP4 stream adapter (Lite-safe)."""

    key: str = "txxx"
    title: str = "TXXX"
    mirrors: tuple[str, ...] = (TXXX_BASE,)
    requires_webengine_catalog: bool = False
    requires_webengine_stream: bool = False

    def categories(self) -> list[VhubCategory]:
        return list(TXXX_CATEGORIES)

    def build_list_url(self, category: str = "", page: int = 1, base: str | None = None) -> str:
        root = (base or self.active_base or TXXX_BASE).rstrip("/")
        pg = max(1, int(page or 1))
        cat_key = str(category or "").strip()
        spec = _TXXX_CATEGORY_MAP.get(cat_key, TXXX_CATEGORIES[0]).path_or_tid
        sort_part, _, filter_part = spec.partition("|")
        sort_slug = sort_part or "latest-updates"
        flt = filter_part or ".."
        if flt == "..":
            return f"{root}/api/json/videos2/86400/str/{sort_slug}/{DEFAULT_PER_PAGE}/..{pg}.json"
        return f"{root}/api/json/videos2/86400/str/{sort_slug}/{DEFAULT_PER_PAGE}/{flt}.{pg}.all.json"

    def build_search_url(self, query: str, page: int = 1, base: str | None = None) -> str:
        root = (base or self.active_base or TXXX_BASE).rstrip("/")
        pg = max(1, int(page or 1))
        cleaned = " ".join(str(query or "").split())
        if not cleaned:
            return self.build_list_url(TXXX_CATEGORIES[0].key, page=pg, base=root)
        encoded = quote_plus(cleaned)
        return f"{root}/api/json/videos2/259200/str/relevance/{DEFAULT_PER_PAGE}/search..{pg}.json?s={encoded}"


def create_adapter() -> TxxxAdapter:
    """Return a default configured :class:`TxxxAdapter` instance."""
    return TxxxAdapter()


__all__ = [
    "TXXX_BASE",
    "TXXX_CATEGORIES",
    "TxxxAdapter",
    "create_adapter",
    "decode_tubecorporate_url",
    "parse_videofile_json",
]
