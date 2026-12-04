"""Standard MacCMS v10 VOD JSON adapter for 聚合视频 (vhub).

Works 100% offline-testable and Lite-safe (pure JSON over HTTP, zero WebEngine
needed). When ``ac=detail`` responses already include ``vod_play_url``, stream
resolution completes immediately with zero extra detail HTTP request.
"""
from __future__ import annotations

from collections.abc import Callable
from html import unescape as html_unescape
import json
import re
import threading
import time
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from ..cinema_models import parse_maccms_play_urls
from ..vhub_models import (
    DEFAULT_DESKTOP_UA,
    VhubCatalogPage,
    VhubCategory,
    VhubSiteAdapter,
    VhubStreamResult,
    VhubVideoItem,
    _get_health_tracker,
    extract_av_code,
    is_compliant_vhub_text,
    normalize_relative_url,
    validate_vhub_url,
)

_OPTIONAL_CATEGORY_TIMEOUT_S = 3.5

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def _clean_text(value: Any, *, max_len: int = 160) -> str:
    txt = html_unescape(_HTML_TAG_RE.sub("", str(value or ""))).strip()
    txt = _WS_RE.sub(" ", txt)
    return txt[:max_len]


def _normalize_duration(value: Any) -> str:
    raw = _clean_text(value, max_len=24)
    if not raw or raw in ("0", "00:00", "0:00"):
        return ""
    if raw.isdigit():
        secs = int(raw)
        if secs <= 0:
            return ""
        h, rem = divmod(secs, 3600)
        m, s = divmod(rem, 60)
        return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"
    return raw


class MacCmsVodAdapter(VhubSiteAdapter):
    """MacCMS v10 ``api.php/provide/vod/`` JSON adapter (works on both Full and Lite)."""

    requires_webengine_catalog: bool = False
    requires_webengine_stream: bool = False

    def __init__(
        self,
        *,
        key: str,
        title: str,
        api_url: str,
        mirrors: tuple[str, ...] = (),
        default_categories: tuple[VhubCategory, ...] = (),
        category_filter: Callable[[str], bool] | None = None,
        timeout: float = 10.0,
        allow_loopback_for_tests: bool = False,
    ) -> None:
        self.key = str(key or "").strip()
        self.title = str(title or self.key).strip()
        self._tls = threading.local()
        self._timeout: float | tuple[float, float] = float(timeout)
        self._allow_loopback_for_tests = bool(allow_loopback_for_tests)
        self._category_filter = category_filter

        raw_mirrors = [api_url, *mirrors]
        valid_mirrors: list[str] = []
        for u in raw_mirrors:
            u_str = str(u or "").strip()
            if not u_str:
                continue
            safe = validate_vhub_url(u_str, allow_loopback_for_tests=self._allow_loopback_for_tests)
            if safe not in valid_mirrors:
                valid_mirrors.append(safe)
        if not valid_mirrors:
            raise ValueError("MacCMS 接口地址不能为空")
        self.mirrors = tuple(valid_mirrors)
        self._default_categories: tuple[VhubCategory, ...] = (
            tuple(default_categories) if default_categories else (VhubCategory("all", "全部最新", ""),)
        )
        self._dynamic_categories: tuple[VhubCategory, ...] = ()
        self._categories_probed: bool = False

    @property
    def timeout(self) -> float | tuple[float, float]:
        override = getattr(self._tls, "timeout_override", None)
        return self._timeout if override is None else override

    @timeout.setter
    def timeout(self, value: float | tuple[float, float]) -> None:
        self._timeout = value

    @property
    def api_url(self) -> str:
        return self.mirrors[0]

    def categories(self) -> list[VhubCategory]:
        if self._dynamic_categories:
            return list(self._dynamic_categories)
        return list(self._default_categories)

    def _build_api_url(self, params: dict[str, str], base: str | None = None) -> str:
        endpoint = str(base or self.api_url).strip()
        sp = urlsplit(endpoint)
        merged = dict(parse_qsl(sp.query, keep_blank_values=True))
        for k, v in params.items():
            if v is not None and str(v) != "":
                merged[k] = str(v)
        query = urlencode(merged)
        return urlunsplit((sp.scheme, sp.netloc, sp.path, query, ""))

    def build_list_url(self, category: str = "", page: int = 1, base: str | None = None) -> str:
        pg = max(1, int(page or 1))
        params: dict[str, str] = {"ac": "detail", "pg": str(pg)}
        cat = str(category or "").strip()
        if cat and cat != "all":
            params["t"] = cat
        return self._build_api_url(params, base=base)

    def build_search_url(self, query: str, page: int = 1, base: str | None = None) -> str:
        pg = max(1, int(page or 1))
        params: dict[str, str] = {"ac": "detail", "pg": str(pg), "wd": str(query or "").strip()}
        return self._build_api_url(params, base=base)

    def _parse_class_list(self, raw_classes: Any) -> tuple[VhubCategory, ...]:
        if not isinstance(raw_classes, list) or not raw_classes:
            return ()
        cats: list[VhubCategory] = [VhubCategory("all", "全部最新", "")]
        seen_keys = {"all"}
        for row in raw_classes:
            if not isinstance(row, dict):
                continue
            tid = str(row.get("type_id") or "").strip()
            name = _clean_text(row.get("type_name") or "", max_len=24)
            if not tid or not name or tid in seen_keys:
                continue
            if not is_compliant_vhub_text(name, is_category=True):
                continue
            if self._category_filter is not None and not self._category_filter(name):
                continue
            seen_keys.add(tid)
            cats.append(VhubCategory(key=tid, label=name, path_or_tid=tid))
        return tuple(cats) if len(cats) > 1 else ()

    def _item_from_row(self, row: dict[str, Any], *, base_url: str) -> VhubVideoItem | None:
        if not isinstance(row, dict):
            return None
        vod_id = str(row.get("vod_id") or "").strip()
        title = _clean_text(row.get("vod_name") or "")
        if not title or not is_compliant_vhub_text(title):
            return None
        type_name = _clean_text(row.get("type_name") or "", max_len=16)
        if type_name and not is_compliant_vhub_text(type_name, is_category=True):
            return None

        raw_pic = str(row.get("vod_pic") or "").strip()
        cover_url = normalize_relative_url(raw_pic, base_url)
        if cover_url:
            try:
                cover_url = validate_vhub_url(cover_url, allow_loopback_for_tests=self._allow_loopback_for_tests)
            except ValueError:
                cover_url = ""

        remarks = _clean_text(row.get("vod_remarks") or "", max_len=16)
        duration = _normalize_duration(row.get("vod_duration") or "")
        badge = remarks[:12] if remarks else type_name[:12]
        code = extract_av_code(title)

        vod_play_from = str(row.get("vod_play_from") or "")
        vod_play_url = str(row.get("vod_play_url") or "")
        routes = parse_maccms_play_urls(
            vod_play_from,
            vod_play_url,
            source_id=self.key,
            source_name=self.title,
            remarks=remarks,
        )

        direct_play_url = ""
        extra_play_urls: list[tuple[str, str]] = []
        seen_stream_urls: set[str] = set()
        for rt in routes:
            rt_short = rt.name.split(" · ", 1)[-1].strip() if " · " in rt.name else rt.name
            for ep in rt.episodes:
                try:
                    safe_stream = validate_vhub_url(
                        ep.url,
                        allow_loopback_for_tests=self._allow_loopback_for_tests,
                    )
                except ValueError:
                    continue
                if safe_stream in seen_stream_urls:
                    continue
                seen_stream_urls.add(safe_stream)
                label = ep.name if len(rt.episodes) > 1 else (rt_short or ep.name or "高清")
                if not direct_play_url:
                    direct_play_url = safe_stream
                else:
                    extra_play_urls.append((label[:24], safe_stream))

        # If vod_play_url was explicitly provided in ac=detail yet had zero valid direct streams, skip
        if vod_play_url.strip() and not direct_play_url:
            return None

        detail_url = (
            self._build_api_url({"ac": "detail", "ids": vod_id}, base=base_url)
            if vod_id
            else (base_url or self.api_url)
        )
        cov_hdrs = tuple(self.cover_headers(cover_url).items()) if cover_url else ()
        return VhubVideoItem(
            site_key=self.key,
            video_id=vod_id or title,
            title=title,
            url=detail_url,
            cover_url=cover_url,
            duration=duration,
            badge=badge,
            code=code,
            preview_url="",
            cover_headers=cov_hdrs,
            direct_play_url=direct_play_url,
            extra_play_urls=tuple(extra_play_urls[:16]),
        )

    def parse_catalog_json(
        self,
        payload: dict[str, Any] | str,
        *,
        base_url: str = "",
        page: int = 1,
    ) -> VhubCatalogPage:
        """Parse a MacCMS ``ac=detail`` or ``ac=list`` JSON payload."""
        if isinstance(payload, str):
            text = payload.lstrip("\ufeff").strip()
            if not text:
                return VhubCatalogPage(
                    site_key=self.key,
                    items=(),
                    page=max(1, int(page or 1)),
                    has_next=False,
                    categories=tuple(self.categories()),
                )
            data = json.loads(text)
        elif isinstance(payload, dict):
            data = payload
        else:
            raise ValueError("MacCMS 响应不是 JSON 对象")

        if not isinstance(data, dict):
            raise ValueError("MacCMS 响应不是 JSON 对象")

        raw_classes = data.get("class")
        parsed_cats = self._parse_class_list(raw_classes)
        if parsed_cats:
            self._dynamic_categories = parsed_cats
            self._categories_probed = True
        elif isinstance(raw_classes, list) and raw_classes:
            self._categories_probed = True

        pg_num = max(1, int(page or 1))
        root_base = base_url or self.api_url
        items: list[VhubVideoItem] = []
        for row in data.get("list") or ():
            it = self._item_from_row(row, base_url=root_base)
            if it is not None:
                items.append(it)

        try:
            pagecount = int(data.get("pagecount") or 0)
        except (TypeError, ValueError):
            pagecount = 0
        try:
            limit_val = int(data.get("limit") or 12)
        except (TypeError, ValueError):
            limit_val = 12
        has_next = (pg_num < pagecount) if pagecount > 0 else (len(items) >= max(8, limit_val))

        return VhubCatalogPage(
            site_key=self.key,
            items=tuple(items),
            page=pg_num,
            has_next=has_next,
            categories=tuple(self.categories()),
        )

    def parse_catalog_html(self, html: str, *, base_url: str = "", page: int = 1) -> VhubCatalogPage:
        return self.parse_catalog_json(html, base_url=base_url, page=page)

    def _ordered_maccms_mirrors(self) -> tuple[str, ...]:
        """Order ``self.mirrors`` via ``SiteHealthTracker`` while preserving trailing slashes."""
        if len(self.mirrors) <= 1 or not self.key:
            return self.mirrors
        tracker = _get_health_tracker()
        if tracker is None:
            return self.mirrors
        by_stripped: dict[str, str] = {}
        for m in self.mirrors:
            s = str(m or "").strip().rstrip("/")
            if s and s not in by_stripped:
                by_stripped[s] = m
        try:
            ordered_stripped = tracker.ordered_mirrors(self.key, list(by_stripped.keys()))
            resolved = [by_stripped[s] for s in ordered_stripped if s in by_stripped]
            if resolved:
                return tuple(resolved)
        except Exception:  # noqa: BLE001
            pass
        return self.mirrors

    def fetch_catalog(
        self,
        category: str = "",
        page: int = 1,
        *,
        query: str = "",
        session: Any = None,
        cookies: dict[str, str] | None = None,
        stop: Callable[[], bool] | None = None,
    ) -> VhubCatalogPage:
        pg = max(1, int(page or 1))
        tracker = _get_health_tracker() if self.key else None
        last_exc: Exception | None = None
        for base in self._ordered_maccms_mirrors():
            if stop is not None and stop():
                break
            url = (
                self.build_search_url(query, page=pg, base=base)
                if str(query or "").strip()
                else self.build_list_url(category=category, page=pg, base=base)
            )
            t0 = time.perf_counter()
            try:
                text, _final_url = self._http_get_text(
                    url,
                    session=session,
                    cookies=cookies,
                    stop=stop,
                    referer=base,
                )
                elapsed_ms = max(1, int(round((time.perf_counter() - t0) * 1000.0)))
                result = self.parse_catalog_json(text, base_url=base, page=pg)
                if tracker is not None and self.key:
                    tracker.record_success(self.key, base, elapsed_ms)
                # Some MacCMS endpoints only return "class" on ac=list: probe at most once on page 1
                # when payload["class"] was absent and dynamic categories are not yet cached.
                if (
                    not self._dynamic_categories
                    and not self._categories_probed
                    and pg == 1
                    and not str(query or "").strip()
                    and (not category or category == "all")
                ):
                    if stop is None or not stop():
                        self._categories_probed = True
                        base_t = self._timeout
                        if isinstance(base_t, tuple):
                            capped_t: float | tuple[float, float] = (
                                min(float(base_t[0]), _OPTIONAL_CATEGORY_TIMEOUT_S),
                                min(float(base_t[1]), _OPTIONAL_CATEGORY_TIMEOUT_S),
                            )
                        else:
                            capped_t = min(float(base_t), _OPTIONAL_CATEGORY_TIMEOUT_S)
                        self._tls.timeout_override = capped_t
                        try:
                            cat_url = self._build_api_url({"ac": "list", "pg": "1"}, base=base)
                            cat_text, _ = self._http_get_text(
                                cat_url,
                                session=session,
                                cookies=cookies,
                                stop=stop,
                                referer=base,
                            )
                            cat_data = json.loads(cat_text.lstrip("\ufeff").strip())
                            parsed_cats = self._parse_class_list(
                                cat_data.get("class") if isinstance(cat_data, dict) else None
                            )
                            if parsed_cats:
                                self._dynamic_categories = parsed_cats
                                result = VhubCatalogPage(
                                    site_key=result.site_key,
                                    items=result.items,
                                    page=result.page,
                                    has_next=result.has_next,
                                    categories=parsed_cats,
                                )
                        except Exception:  # noqa: BLE001 - optional category lookup
                            pass
                        finally:
                            self._tls.timeout_override = None
                return result
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if tracker is not None and self.key and not (stop is not None and stop()):
                    tracker.record_failure(self.key, base, str(exc)[:120])
        if last_exc is not None:
            raise last_exc
        return VhubCatalogPage(
            site_key=self.key,
            items=(),
            page=pg,
            has_next=False,
            categories=tuple(self.categories()),
        )

    def resolve_stream_static(
        self,
        item: VhubVideoItem,
        *,
        session: Any = None,
        cookies: dict[str, str] | None = None,
        stop: Callable[[], bool] | None = None,
    ) -> VhubStreamResult | None:
        # Fast path: direct stream URL already came in ac=detail (zero network!)
        if item.direct_play_url:
            return super().resolve_stream_static(item, session=session, cookies=cookies, stop=stop)

        if not item.video_id:
            return None
        tracker = _get_health_tracker() if self.key else None
        for base in self._ordered_maccms_mirrors():
            if stop is not None and stop():
                return None
            url = self._build_api_url({"ac": "detail", "ids": item.video_id}, base=base)
            t0 = time.perf_counter()
            try:
                text, _ = self._http_get_text(url, session=session, cookies=cookies, stop=stop, referer=base)
                elapsed_ms = max(1, int(round((time.perf_counter() - t0) * 1000.0)))
                catalog = self.parse_catalog_json(text, base_url=base, page=1)
                if catalog.items and catalog.items[0].direct_play_url:
                    if tracker is not None and self.key:
                        tracker.record_success(self.key, base, elapsed_ms)
                    return super().resolve_stream_static(catalog.items[0], session=session, cookies=cookies, stop=stop)
            except Exception as exc:  # noqa: BLE001
                if tracker is not None and self.key and not (stop is not None and stop()):
                    tracker.record_failure(self.key, base, str(exc)[:120])
                continue
        return None

    def stream_headers(self, stream_url: str, referer_url: str = "") -> dict[str, str]:
        del stream_url, referer_url
        return {"User-Agent": DEFAULT_DESKTOP_UA}


__all__ = ["MacCmsVodAdapter"]
