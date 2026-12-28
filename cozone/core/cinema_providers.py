"""Reusable Cinema Site Adapter framework + Hard Playability Gate (rrdynb.com primary + MacCMS v10 resolver pool)."""
from __future__ import annotations

from abc import ABC, abstractmethod
import atexit
from collections import OrderedDict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from dataclasses import replace
import html
import inspect
import json
import re
import threading
import time
from typing import Any, Callable, Iterable, Type
from urllib.parse import quote, urljoin, urlsplit
import xml.etree.ElementTree as ET

import requests
from requests.adapters import HTTPAdapter

from . import durable as _durable
from .cinema_models import (
    CinemaCategory,
    CinemaItem,
    CinemaSource,
    PlayEpisode,
    PlayRoute,
    clean_cinema_summary,
    clean_cinema_title,
    detect_quality_badge,
    extract_search_queries,
    extract_year,
    is_direct_stream_url,
    make_item_key,
    merge_cinema_items,
    parse_maccms_play_urls,
    title_match_score,
)
from .cinema_sources import (
    CINEMA_SOURCE_KINDS as CINEMA_SOURCE_KINDS,
    SHARED_CDN_GROUPS,
    default_cinema_sources,
    is_dead_stream_url,
    is_source_hygiene_demoted,
    validate_cinema_endpoint,
)
from .netdisk_search_adapters import decode_html_bytes

_ADULT_CATEGORY_WORDS: tuple[str, ...] = (
    "福利",
    "伦理",
    "成人",
    "写真",
    "三级",
    "里番",
    "情色",
    "热舞",
    "无码",
    "有码",
)
_SEARCH_DISABLED_HINTS: tuple[str, ...] = (
    "暂不支持搜索",
    "禁止搜索",
    "关闭搜索",
    "不支持搜索",
)

_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)
CINEMA_POOL_CONNECTIONS = 96
CINEMA_POOL_MAXSIZE = 96
_CINEMA_SEARCH_CONNECT_TIMEOUT_S = 1.2
_CINEMA_SEARCH_READ_TIMEOUT_S = 2.2
_CINEMA_SEARCH_WALL_BUDGET_S = 2.5
_CINEMA_SEARCH_MAX_WORKERS = 24
_WAVE1_FAST_COUNT = 6
_WAVE1_FAST_LATENCY_MS = 1000
_WAVE1_PARTIAL_BUDGET_S = 0.85
_ROUTE_MATCH_FAST_TARGET_UNIQUE = 3
_ROUTE_MATCH_FULL_TARGET_UNIQUE = 6
_ROUTE_MATCH_FAST_GRACE_1_S = 0.18
_ROUTE_MATCH_FAST_GRACE_2_S = 0.10
_ROUTE_MATCH_FULL_GRACE_1_S = 0.35
_ROUTE_MATCH_FULL_GRACE_2_S = 0.22
_MAX_RESP_BYTES = 2 * 1024 * 1024
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_XML_FORBIDDEN_DECL_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY|NOTATION)\b", re.I)
_XML_ILLEGAL_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")

# Measured baseline latencies (ms) for verified fast built-in VOD resolvers used before local health probes run
_BUILTIN_SEED_LATENCY_MS: dict[str, int] = {
    "vod_jyzy_cdn": 281,
    "vod_jisu_cdn": 285,
    "vod_suoni_cdn": 311,
    "vod_guangsu": 340,
    "vod_dytt": 343,
    "vod_ikun": 460,
    "vod_huohu_zy": 532,
    "vod_xinlang": 560,
    "vod_sdzy_cdn": 593,
    "vod_zuid": 620,
    "vod_jyzy": 650,
    "vod_okzy_cdn": 672,
    "vod_ikun_cdn": 702,
    "vod_hongniu": 703,
    "vod_jinying_cdn": 718,
    "vod_huohu": 740,
    "vod_uku": 780,
    "vod_subo": 820,
    "vod_ffzy": 860,
    "vod_lzi_xml": 1016,
    "vod_ikun_xml": 1016,
    "vod_hongniu_cdn": 1218,
    "vod_wujin_com": 1219,
    "vod_wujin_cc": 1235,
    "vod_baofeng": 1328,
    "vod_baofeng_xml": 1438,
    "vod_subo_cdn": 1500,
    "vod_tyyszy": 1500,
    "vod_ffzy_xml": 1516,
    "vod_yhzy": 1532,
    "vod_bdzy": 1562,
    "vod_1080zyku": 1608,
    "vod_360zy": 1703,
    # Cross-platform hygiene demoted sources (kept in table with demoted baseline until local probe recovers)
    "vod_maoyan": 4500,
    "vod_wujin": 4500,
    "vod_shandian": 4500,
    "vod_okzy": 4500,
    "vod_ruyi": 4500,
}
_PAN_LINK_RE = re.compile(
    r"https?://(?:pan\.baidu\.com|pan\.quark\.cn|www\.alipan\.com|www\.aliyundrive\.com|"
    r"drive\.uc\.cn|fast\.uc\.cn|cloud\.189\.cn|pan\.xunlei\.com|www\.123pan\.com|"
    r"www\.123684\.com|www\.123865\.com)[^\s\"'<>]+",
    re.I,
)

# Short-lived in-memory + disk cache so revisiting rrdynb pages / switching categories is instant
_RESOLVE_CACHE_LOCK = threading.Lock()
_RESOLVE_CACHE: dict[str, tuple[float, tuple[PlayRoute, ...]]] = {}
_RESOLVE_INFLIGHT: dict[str, tuple[threading.Event, list[tuple[PlayRoute, ...] | None]]] = {}
_RESOLVE_CACHE_TTL = 1800.0  # 30 min
_RESOLVE_CACHE_LOADED = False

# Shared connection-pooled sessions per proxy string (dramatically cuts TLS handshake overhead)
_MAX_HTTP_POOLS = 8
_HTTP_POOL_LOCK = threading.Lock()
_HTTP_POOLS: OrderedDict[str, requests.Session] = OrderedDict()

# Dynamic per-source health & EWMA latency tracker with automatic circuit-breaker cooldown & disk persistence
_HEALTH_LOCK = threading.Lock()
_SOURCE_HEALTH: dict[str, dict[str, float]] = {}
_SEARCH_UNSUPPORTED: dict[str, float] = {}
_SEARCH_UNSUPPORTED_TTL = 3600.0
_HEALTH_LOADED = False
_HEALTH_LAST_SAVE = 0.0
_CIRCUIT_FAIL_THRESHOLD = 3
_CIRCUIT_COOLDOWN_SEC = 600.0
_MALFORMED_COOLDOWN_SEC = 180.0
_HTML_ERROR_PREFIXES: tuple[str, ...] = (
    "<!doctype",
    "<html",
    "<head",
    "<body",
    "<script",
    "<title",
    "<?xml",
    "<br",
    "<b>",
)


class MalformedUpstreamError(RuntimeError):
    """Raised when an upstream VOD source returns malformed HTML/JSON/XML instead of valid MacCMS VOD data."""


def validate_maccms_json_payload(raw_text: str, *, content_type: str = "") -> dict[str, Any]:
    """Validate that *raw_text* is a genuine MacCMS v10 JSON VOD payload rather than an HTML/error page."""
    stripped = str(raw_text or "").lstrip("\ufeff \t\r\n")
    if not stripped:
        raise MalformedUpstreamError("片源返回空响应")
    head_low = stripped[:256].lower()
    ctype_low = str(content_type or "").lower()
    if head_low.startswith(_HTML_ERROR_PREFIXES) or (
        stripped.startswith("<") and ("html" in ctype_low or "</" in stripped[:512])
    ):
        raise MalformedUpstreamError("片源返回 HTML 页面而非 MacCMS JSON")
    try:
        data = json.loads(stripped)
    except ValueError as exc:
        raise MalformedUpstreamError("片源未返回标准 JSON") from exc
    if not isinstance(data, dict):
        raise MalformedUpstreamError("片源 JSON 根节点非对象")
    vod_list = data.get("list")
    if not isinstance(vod_list, list):
        raise MalformedUpstreamError("片源 JSON 缺少标准 MacCMS list 字段")
    if vod_list:
        has_vod_entry = any(
            isinstance(row, dict) and ("vod_name" in row or "vod_id" in row)
            for row in vod_list
        )
        if not has_vod_entry:
            raise MalformedUpstreamError("片源 JSON 缺少有效 MacCMS VOD 字段")
    else:
        raw_code = data.get("code")
        if isinstance(raw_code, int) and raw_code >= 400:
            raise MalformedUpstreamError(f"片源返回异常状态码 {raw_code}")
    return data


_MACCMS_VOD_KINDS: tuple[str, ...] = ("maccms_json", "maccms_xml")
_RESOLVER_VOD_KINDS: tuple[str, ...] = ("maccms_json", "maccms_xml", "m3u_playlist")


def _try_get_health_router():
    """Soft-import optional shared ``cozone.core.source_health_router`` when available."""
    import importlib
    import sys

    mod = sys.modules.get("cozone.core.source_health_router")
    if mod is not None:
        return mod
    try:
        return importlib.import_module("cozone.core.source_health_router")
    except Exception:
        return None


def _resolve_router_targets(shr):
    targets = [shr]
    for getter_name in ("shared_source_router", "default_router"):
        getter = getattr(shr, getter_name, None)
        if callable(getter):
            try:
                inst = getter()
                if inst is not None:
                    targets.append(inst)
            except Exception:
                pass
    return targets


def _router_record_health(source_id: str, *, ok: bool, latency_ms: int) -> None:
    shr = _try_get_health_router()
    if shr is None:
        return
    for target in _resolve_router_targets(shr):
        if target is None:
            continue
        for fn_name in ("record_source_health", "record_outcome", "record"):
            fn = getattr(target, fn_name, None)
            if not callable(fn):
                continue
            for call in (
                lambda f=fn: f("cinema", source_id, ok=ok, latency_ms=latency_ms),
                lambda f=fn: f(source_id, ok=ok, latency_ms=latency_ms),
                lambda f=fn: f(source_id, ok, latency_ms),
            ):
                try:
                    call()
                    return
                except TypeError:
                    continue
                except Exception:
                    return


def _router_query_latency_ms(source_id: str) -> int:
    shr = _try_get_health_router()
    if shr is None:
        return 0
    for target in _resolve_router_targets(shr):
        if target is None:
            continue
        for fn_name in ("get_source_latency_ms", "get_ewma_ms", "get_latency_ms"):
            fn = getattr(target, fn_name, None)
            if not callable(fn):
                continue
            for call in (
                lambda f=fn: f("cinema", source_id),
                lambda f=fn: f(source_id),
            ):
                try:
                    val = call()
                    if isinstance(val, (int, float)) and val > 0:
                        return int(round(float(val)))
                except TypeError:
                    continue
                except Exception:
                    break
    return 0


def builtin_vod_sources(*, enabled_only: bool = True) -> tuple[CinemaSource, ...]:
    """Return built-in MacCMS (JSON/XML) / direct VOD providers ordered by measured TTFB latency & reliability."""
    return tuple(
        s
        for s in default_cinema_sources()
        if s.kind in _RESOLVER_VOD_KINDS and (s.enabled if enabled_only else True)
    )


def mark_search_unsupported(source_id: str) -> None:
    """Mark a VOD source as catalog-only for keyword search without penalizing its browse health."""
    sid = str(source_id or "").strip()
    if not sid:
        return
    with _HEALTH_LOCK:
        _SEARCH_UNSUPPORTED[sid] = time.monotonic() + _SEARCH_UNSUPPORTED_TTL


def is_search_supported(source_id: str) -> bool:
    sid = str(source_id or "").strip()
    if not sid:
        return False
    now = time.monotonic()
    with _HEALTH_LOCK:
        exp = _SEARCH_UNSUPPORTED.get(sid, 0.0)
        if exp > now:
            return False
        if exp > 0.0:
            _SEARCH_UNSUPPORTED.pop(sid, None)
        return True


def _health_file_path():
    from .settings import app_dir

    return app_dir() / "cinema_health.json"


def _load_disk_source_health() -> None:
    global _HEALTH_LOADED
    with _HEALTH_LOCK:
        if _HEALTH_LOADED:
            return
        _HEALTH_LOADED = True
        try:
            fp = _health_file_path()
            if not fp.is_file():
                return
            data = json.loads(fp.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return
            now_wall = time.time()
            for sid, entry in data.items():
                if not isinstance(entry, dict):
                    continue
                if now_wall - float(entry.get("updated_at") or 0) > 172_800.0:
                    continue
                _SOURCE_HEALTH[str(sid)] = {
                    "ewma_ms": max(30.0, min(15_000.0, float(entry.get("ewma_ms") or 600.0))),
                    "ok_cnt": max(0.0, float(entry.get("ok_cnt") or 0.0)),
                    "fail_cnt": max(0.0, float(entry.get("fail_cnt") or 0.0)),
                    "consec_fail": 0.0,  # Always give sources a fresh chance after app restart
                    "malformed_fail": max(0.0, float(entry.get("malformed_fail") or 0.0)),
                    "cooldown_until": 0.0,
                }
        except Exception:
            pass


def _save_disk_source_health(*, force: bool = False) -> None:
    global _HEALTH_LAST_SAVE
    now_m = time.monotonic()
    if not force and (now_m - _HEALTH_LAST_SAVE) < 8.0:
        return
    try:
        with _HEALTH_LOCK:
            _HEALTH_LAST_SAVE = now_m
            now_wall = time.time()
            dump = {
                sid: {
                    "ewma_ms": round(st.get("ewma_ms", 600.0), 1),
                    "ok_cnt": int(st.get("ok_cnt", 0.0)),
                    "fail_cnt": int(st.get("fail_cnt", 0.0)),
                    "malformed_fail": int(st.get("malformed_fail", 0.0)),
                    "updated_at": now_wall,
                }
                for sid, st in _SOURCE_HEALTH.items()
            }
        fp = _health_file_path()
        _durable.atomic_write_text(
            fp,
            json.dumps(dump, ensure_ascii=False),
            encoding="utf-8",
            retries=_durable.BACKGROUND_RETRIES,
            max_wait=_durable.BACKGROUND_MAX_WAIT,
        )
    except Exception:
        pass


def record_source_health(
    source_id: str,
    *,
    ok: bool,
    latency_ms: int = 0,
    malformed: bool = False,
) -> None:
    """Update EWMA latency & circuit-breaker state for a cinema source node.

    When ``ok=False`` and ``malformed=True`` (upstream returned HTML/error/non-MacCMS JSON/XML),
    immediately applies fast-failure demotion and cooldown so Wave-1 drops the broken source on the first hit.
    """
    _load_disk_source_health()
    sid = str(source_id or "").strip()
    if not sid:
        return
    now = time.monotonic()
    with _HEALTH_LOCK:
        st = _SOURCE_HEALTH.setdefault(
            sid,
            {
                "ewma_ms": 600.0,
                "ok_cnt": 0.0,
                "fail_cnt": 0.0,
                "consec_fail": 0.0,
                "malformed_fail": 0.0,
                "cooldown_until": 0.0,
            },
        )
        if ok:
            ms = max(20.0, min(15_000.0, float(latency_ms or 500)))
            was_demoted = st.get("malformed_fail", 0.0) > 0.0 or st.get("cooldown_until", 0.0) > now
            st["ewma_ms"] = ms if (st["ok_cnt"] == 0 or was_demoted) else (st["ewma_ms"] * 0.65 + ms * 0.35)
            st["ok_cnt"] += 1.0
            st["consec_fail"] = 0.0
            st["malformed_fail"] = 0.0
            st["cooldown_until"] = 0.0
        else:
            st["fail_cnt"] += 1.0
            if malformed:
                st["malformed_fail"] = st.get("malformed_fail", 0.0) + 1.0
                st["consec_fail"] += 2.0
                st["ewma_ms"] = min(15_000.0, max(st["ewma_ms"] * 1.8 + 1200.0, 2500.0))
                cd = _CIRCUIT_COOLDOWN_SEC if st["consec_fail"] >= _CIRCUIT_FAIL_THRESHOLD else _MALFORMED_COOLDOWN_SEC
                st["cooldown_until"] = max(st.get("cooldown_until", 0.0), now + cd)
            else:
                st["consec_fail"] += 1.0
                st["ewma_ms"] = min(15_000.0, st["ewma_ms"] * 1.35 + 400.0)
                if st["consec_fail"] >= _CIRCUIT_FAIL_THRESHOLD:
                    st["cooldown_until"] = now + _CIRCUIT_COOLDOWN_SEC
    _router_record_health(sid, ok=ok, latency_ms=int(latency_ms or 0))
    _save_disk_source_health()


def get_source_health(source_id: str) -> dict[str, float]:
    _load_disk_source_health()
    with _HEALTH_LOCK:
        st = _SOURCE_HEALTH.get(str(source_id or "").strip())
        return dict(st) if st is not None else {}


def get_source_latency_ms(source_id: str) -> int:
    st = get_source_health(source_id)
    if st and st.get("ok_cnt", 0) > 0:
        return int(round(st["ewma_ms"]))
    router_ms = _router_query_latency_ms(str(source_id or "").strip())
    if router_ms > 0:
        return router_ms
    return 0


def effective_source_latency_ms(source_id: str, *, default_ms: int = 950) -> int:
    """Resolve effective EWMA latency (ms) from local health table, optional health router, or measured seed table."""
    sid = str(source_id or "").strip()
    if not sid:
        return default_ms
    st = get_source_health(sid)
    if st:
        if st.get("ok_cnt", 0.0) > 0.0 and st.get("malformed_fail", 0.0) <= 0.0:
            return int(round(st["ewma_ms"]))
        if st.get("fail_cnt", 0.0) > 0.0:
            return int(round(max(1800.0, st.get("ewma_ms", 1800.0))))
    router_ms = _router_query_latency_ms(sid)
    if router_ms > 0:
        return router_ms
    if is_source_hygiene_demoted(sid):
        return 4500
    seed_ms = _BUILTIN_SEED_LATENCY_MS.get(sid, 0)
    if seed_ms > 0:
        return seed_ms
    return default_ms


def rank_sources_by_health(sources: Iterable[CinemaSource]) -> list[CinemaSource]:
    """Sort resolver nodes: healthy & lowest EWMA latency first; failing/circuit-broken/hygiene-demoted nodes demoted."""
    _load_disk_source_health()
    now = time.monotonic()
    src_list = list(sources)
    with _HEALTH_LOCK:
        snap = {k: dict(v) for k, v in _SOURCE_HEALTH.items()}

    def _key(pair: tuple[int, CinemaSource]) -> tuple[int, float, int]:
        orig_idx, s = pair
        st = snap.get(s.id)
        if not st:
            router_ms = _router_query_latency_ms(s.id)
            if router_ms > 0:
                return (0, float(router_ms), orig_idx)
            if is_source_hygiene_demoted(s.id):
                return (2, 4500.0 + orig_idx * 15.0, orig_idx)
            seed_ms = _BUILTIN_SEED_LATENCY_MS.get(s.id)
            score = float(seed_ms) if seed_ms is not None else (700.0 + orig_idx * 15.0)
            return (1, score, orig_idx)
        ok_cnt = st.get("ok_cnt", 0.0)
        fail_cnt = st.get("fail_cnt", 0.0)
        malformed_fail = st.get("malformed_fail", 0.0)
        if st.get("cooldown_until", 0.0) > now:
            bucket = 3
        elif malformed_fail > 0.0 or (ok_cnt <= 0.0 and fail_cnt > 0.0):
            # Fast failover: a node returning malformed payloads or failing without proven success yields to healthy peers
            bucket = 2
        else:
            bucket = 0
        total = ok_cnt + fail_cnt
        fail_ratio = (fail_cnt / total) if total > 0 else 0.0
        score_ms = st.get("ewma_ms", 700.0) + fail_ratio * 2500.0 + malformed_fail * 2000.0
        return (bucket, score_ms, orig_idx)

    return [s for _i, s in sorted(enumerate(src_list), key=_key)]


def partition_search_waves(
    sources: Iterable[CinemaSource],
    *,
    wave1_size: int = _WAVE1_FAST_COUNT,
    fast_threshold_ms: int = _WAVE1_FAST_LATENCY_MS,
) -> tuple[list[CinemaSource], list[CinemaSource]]:
    """Split ranked resolvers into Wave-1 (Top-6 ``< 1.0s`` fast healthy sources) and Wave-2 background sources."""
    ranked = rank_sources_by_health(sources)
    if not ranked:
        return [], []
    cap = max(1, int(wave1_size))
    now = time.monotonic()
    with _HEALTH_LOCK:
        snap = {k: dict(v) for k, v in _SOURCE_HEALTH.items()}

    wave1: list[CinemaSource] = []
    deferred_twins: list[CinemaSource] = []
    wave2: list[CinemaSource] = []
    seen_cdn_groups: set[str] = set()
    for src in ranked:
        st = snap.get(src.id)
        in_cooldown = bool(st and st.get("cooldown_until", 0.0) > now)
        unproven_fail = bool(st and st.get("ok_cnt", 0.0) <= 0.0 and st.get("fail_cnt", 0.0) > 0.0)
        malformed_demoted = bool(st and st.get("malformed_fail", 0.0) > 0.0)
        proven_healthy = bool(st and st.get("ok_cnt", 0.0) > 0.0 and not in_cooldown and not malformed_demoted)
        hygiene_demoted = is_source_hygiene_demoted(src.id) and not proven_healthy
        eff_ms = effective_source_latency_ms(src.id, default_ms=950)
        eligible = (
            not in_cooldown
            and not unproven_fail
            and not malformed_demoted
            and not hygiene_demoted
            and eff_ms < fast_threshold_ms
        )
        if len(wave1) < cap and eligible:
            cdn_grp = SHARED_CDN_GROUPS.get(src.id)
            if cdn_grp and cdn_grp in seen_cdn_groups:
                deferred_twins.append(src)
            else:
                if cdn_grp:
                    seen_cdn_groups.add(cdn_grp)
                wave1.append(src)
        else:
            wave2.append(src)

    if len(wave1) < cap and deferred_twins:
        need = cap - len(wave1)
        wave1.extend(deferred_twins[:need])
        wave2 = deferred_twins[need:] + wave2
    elif deferred_twins:
        wave2 = deferred_twins + wave2

    if not wave1:
        wave1 = ranked[:cap]
        wave2 = ranked[cap:]
    return wave1, wave2


def sort_item_routes_by_latency(item: CinemaItem) -> CinemaItem:
    """Order routes on a CinemaItem so the lowest-latency healthy route is first (default preferred route)."""
    if not item.routes:
        return item
    hydrated: list[tuple[tuple[int, int, int, int, int, int], PlayRoute]] = []
    for idx, rt in enumerate(item.routes):
        measured_ms = rt.latency_ms if rt.latency_ms > 0 else get_source_latency_ms(rt.source_id)
        if measured_ms > 0 and rt.latency_ms <= 0:
            rt = replace(rt, latency_ms=measured_ms)
        if rt.latency_ms > 0:
            lat_tier, sort_ms = 0, rt.latency_ms
        elif rt.source_id in _BUILTIN_SEED_LATENCY_MS:
            lat_tier, sort_ms = 1, _BUILTIN_SEED_LATENCY_MS[rt.source_id]
        else:
            lat_tier, sort_ms = 2, 950
        has_m3u8 = 1 if any(".m3u8" in ep.url.lower() for ep in rt.episodes[:3]) else 0
        q_rank, _ = detect_quality_badge(f"{rt.quality} {rt.name} {rt.episodes[0].name if rt.episodes else ''}")
        hydrated.append(((lat_tier, sort_ms, -has_m3u8, -q_rank, -len(rt.episodes), idx), rt))
    hydrated.sort(key=lambda pair: pair[0])
    ordered = tuple(rt for _k, rt in hydrated)
    return replace(item, routes=ordered) if ordered != item.routes else item


def merge_and_rank_cinema_items(items: Iterable[CinemaItem]) -> list[CinemaItem]:
    """Merge cross-source CinemaItems by normalized title+year and promote lowest-latency routes to index 0."""
    return [sort_item_routes_by_latency(it) for it in merge_cinema_items(list(items))]


def _invoke_partial_callback(
    cb: Callable[..., None] | None,
    items: list[CinemaItem],
    done_n: int,
    total_n: int,
    statuses: dict[str, str],
) -> None:
    """Invoke a 1-arg ``(items)``, 2-arg ``(items, statuses)``, or 3-arg ``(items, done_n, total_n)`` callback safely."""
    if not callable(cb):
        return
    try:
        sig = inspect.signature(cb)
        params = list(sig.parameters.values())
        has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
        pos_params = [
            p
            for p in params
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        if has_varargs or len(pos_params) >= 3:
            cb(items, done_n, total_n)
            return
        if len(pos_params) == 2:
            p2_name = pos_params[1].name.lower()
            if p2_name.startswith(("done", "count", "completed")):
                cb(items, done_n)
            else:
                cb(items, dict(statuses))
            return
        if len(pos_params) == 1:
            cb(items)
            return
    except (TypeError, ValueError):
        pass
    for attempt in (
        lambda: cb(items, done_n, total_n),
        lambda: cb(items, dict(statuses)),
        lambda: cb(items),
    ):
        try:
            attempt()
            return
        except TypeError:
            continue


def reset_source_health() -> None:
    global _HEALTH_LOADED
    with _HEALTH_LOCK:
        _SOURCE_HEALTH.clear()
        _SEARCH_UNSUPPORTED.clear()
        _HEALTH_LOADED = True


def _close_session_quietly(sess: Any) -> None:
    try:
        sess.close()
    except Exception:  # noqa: BLE001
        pass


def close_cinema_http_pools() -> int:
    """Close and clear all pooled cinema HTTP sessions (also registered via atexit)."""
    with _HTTP_POOL_LOCK:
        sessions = list(_HTTP_POOLS.values())
        _HTTP_POOLS.clear()
    for sess in sessions:
        _close_session_quietly(sess)
    return len(sessions)


atexit.register(close_cinema_http_pools)


def _get_pooled_session(proxy: str | None = None) -> requests.Session:
    key = str(proxy or "")
    evicted: list[requests.Session] = []
    with _HTTP_POOL_LOCK:
        sess = _HTTP_POOLS.get(key)
        if sess is not None:
            _HTTP_POOLS.move_to_end(key)
            return sess
        sess = requests.Session()
        sess.trust_env = False
        sess.headers["User-Agent"] = _DEFAULT_UA
        http_adapter = HTTPAdapter(
            pool_connections=CINEMA_POOL_CONNECTIONS,
            pool_maxsize=CINEMA_POOL_MAXSIZE,
        )
        https_adapter = HTTPAdapter(
            pool_connections=CINEMA_POOL_CONNECTIONS,
            pool_maxsize=CINEMA_POOL_MAXSIZE,
        )
        sess.mount("http://", http_adapter)
        sess.mount("https://", https_adapter)
        if proxy:
            sess.proxies = {"http": proxy, "https": proxy}
        _HTTP_POOLS[key] = sess
        while len(_HTTP_POOLS) > _MAX_HTTP_POOLS:
            _, old_sess = _HTTP_POOLS.popitem(last=False)
            evicted.append(old_sess)
    for old_sess in evicted:
        _close_session_quietly(old_sess)
    return sess


def _cache_file_path():
    from .settings import app_dir

    return app_dir() / "cinema_resolve_cache.json"


def _load_disk_resolve_cache() -> None:
    global _RESOLVE_CACHE_LOADED
    with _RESOLVE_CACHE_LOCK:
        if _RESOLVE_CACHE_LOADED:
            return
        _RESOLVE_CACHE_LOADED = True
        try:
            fp = _cache_file_path()
            if not fp.is_file():
                return
            data = json.loads(fp.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return
            now = time.time()
            mono_now = time.monotonic()
            for k, entry in data.items():
                if not isinstance(entry, dict):
                    continue
                saved_at = float(entry.get("ts") or 0)
                age = now - saved_at
                if age < 0 or age > _RESOLVE_CACHE_TTL:
                    continue
                routes: list[PlayRoute] = []
                for rd in entry.get("routes") or ():
                    eps = tuple(
                        PlayEpisode(name=str(e[0]), url=str(e[1]), index=idx)
                        for idx, e in enumerate(rd.get("eps") or ())
                        if isinstance(e, list) and len(e) == 2
                    )
                    if eps:
                        routes.append(
                            PlayRoute(
                                name=str(rd.get("name") or ""),
                                source_id=str(rd.get("sid") or ""),
                                source_name=str(rd.get("sname") or ""),
                                episodes=eps,
                                is_direct_stream=True,
                            )
                        )
                _RESOLVE_CACHE[k] = (mono_now - age, tuple(routes))
        except Exception:
            pass


def _save_disk_resolve_cache() -> None:
    try:
        fp = _cache_file_path()
        fp.parent.mkdir(parents=True, exist_ok=True)
        now = time.time()
        mono_now = time.monotonic()
        dump: dict[str, dict] = {}
        with _RESOLVE_CACHE_LOCK:
            for k, (ts_mono, routes) in list(_RESOLVE_CACHE.items())[-250:]:
                age = max(0.0, mono_now - ts_mono)
                if age > _RESOLVE_CACHE_TTL:
                    continue
                dump[k] = {
                    "ts": now - age,
                    "routes": [
                        {
                            "name": r.name,
                            "sid": r.source_id,
                            "sname": r.source_name,
                            "eps": [[e.name, e.url] for e in r.episodes],
                        }
                        for r in routes
                    ],
                }
        _durable.atomic_write_text(
            fp,
            json.dumps(dump, ensure_ascii=False),
            encoding="utf-8",
            retries=_durable.BACKGROUND_RETRIES,
            max_wait=_durable.BACKGROUND_MAX_WAIT,
        )
    except Exception:
        pass


def _strip_html(text: str) -> str:
    if not text:
        return ""
    cleaned = _HTML_TAG_RE.sub(" ", str(text))
    cleaned = html.unescape(cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _make_session(source: CinemaSource, *, proxy: str | None = None) -> tuple[requests.Session, dict[str, str], bool]:
    """Return ``(session, extra_headers, should_close)`` reusing pooled TCP/TLS connections."""
    eff_proxy = proxy if (proxy and (source.needs_proxy or bool(proxy))) else None
    hdrs = {"User-Agent": _DEFAULT_UA}
    for k, v in source.headers:
        hdrs[k] = v
    return _get_pooled_session(eff_proxy), hdrs, False


def _read_bounded(resp: requests.Response, limit: int = _MAX_RESP_BYTES) -> bytes:
    buf = bytearray()
    for chunk in resp.iter_content(chunk_size=32768):
        if not chunk:
            continue
        buf.extend(chunk)
        if len(buf) >= limit:
            break
    return bytes(buf[:limit])


def _check_stop(stop) -> None:
    if stop is not None and (stop() if callable(stop) else stop.is_set()):
        raise RuntimeError("已取消请求")


def _timeout_scalar(timeout: float | tuple[float, float] | None, default: float = 6.0) -> float:
    if isinstance(timeout, (tuple, list)) and len(timeout) == 2:
        try:
            return max(0.05, float(timeout[1] or default))
        except (TypeError, ValueError):
            return max(0.05, float(default))
    try:
        val = float(timeout) if timeout is not None else float(default)
        return max(0.05, val)
    except (TypeError, ValueError):
        return max(0.05, float(default))


def _http_timeout_pair(
    timeout: float | tuple[float, float] | None,
    *,
    connect_cap: float = _CINEMA_SEARCH_CONNECT_TIMEOUT_S,
    read_cap: float = _CINEMA_SEARCH_READ_TIMEOUT_S,
) -> tuple[float, float]:
    if isinstance(timeout, (tuple, list)) and len(timeout) == 2:
        c = max(0.05, min(connect_cap, float(timeout[0] or connect_cap)))
        r = max(0.05, min(read_cap, float(timeout[1] or read_cap)))
        return (c, r)
    scalar = _timeout_scalar(timeout, read_cap)
    return (max(0.05, min(connect_cap, scalar)), max(0.05, min(read_cap, scalar)))


# --------------------------------------------------------------------------- Reusable Site Adapter Base & Registry
class CinemaSiteAdapter(ABC):
    """Extensible site adapter contract. Register new sites via ``register_site_adapter``."""

    kind: str = ""

    def __init__(self, source: CinemaSource):
        self.source = source

    @abstractmethod
    def fetch_catalog(
        self,
        *,
        category: str = "",
        page: int = 1,
        keyword: str = "",
        proxy: str | None = None,
        timeout: float = 12.0,
        stop=None,
    ) -> tuple[list[CinemaItem], list[CinemaCategory]]:
        raise NotImplementedError

    def fetch_detail(
        self,
        item: CinemaItem,
        *,
        proxy: str | None = None,
        timeout: float = 12.0,
        stop=None,
    ) -> CinemaItem:
        return item


SITE_ADAPTER_REGISTRY: dict[str, Type[CinemaSiteAdapter]] = {}


def register_site_adapter(kind: str, cls: Type[CinemaSiteAdapter]) -> None:
    """Register a pluggable CinemaSiteAdapter class under ``kind``."""
    SITE_ADAPTER_REGISTRY[str(kind).strip()] = cls


def get_site_adapter(source: CinemaSource) -> CinemaSiteAdapter:
    cls = SITE_ADAPTER_REGISTRY.get(source.kind)
    if cls is None:
        raise ValueError(f"暂不支持的片源协议：{source.kind}")
    return cls(source)


# --------------------------------------------------------------------------- Adapter 1: rrdynb.com (Primary Site)
_RRDYNB_CATEGORIES: tuple[CinemaCategory, ...] = (
    CinemaCategory("all", "首页推荐", "rrdynb_catalog"),
    CinemaCategory("movie", "电影", "rrdynb_catalog"),
    CinemaCategory("dianshiju", "电视剧", "rrdynb_catalog"),
    CinemaCategory("dongman", "动漫", "rrdynb_catalog"),
    CinemaCategory("zongyi", "综艺", "rrdynb_catalog"),
)
_RRDYNB_HOME_THUMB_RE = re.compile(
    r'<a\b[^>]*class="[^"]*stui-vodlist__thumb[^"]*"[^>]*>',
    re.I | re.S,
)
_RRDYNB_PURE_LI_RE = re.compile(
    r'<li\b[^>]*class="[^"]*pure-g[^"]*"[^>]*>(.*?)</li>',
    re.I | re.S,
)
_ATTR_HREF_RE = re.compile(r'href=["\']([^"\']+)["\']', re.I)
_ATTR_TITLE_RE = re.compile(r'title=["\']([^"\']{1,160})["\']', re.I)
_ATTR_ALT_RE = re.compile(r'alt=["\']([^"\']{1,160})["\']', re.I)
_ATTR_ORIG_RE = re.compile(r'(?:data-original|data-src)=["\']([^"\']+)["\']', re.I)
_ATTR_SRC_RE = re.compile(r'src=["\']([^"\']+)["\']', re.I)
_RRDYNB_LIST_PAGE_RE = re.compile(r"href=['\"]([^'\"]*list_(\d+)_\d+\.html)['\"]", re.I)


def _clean_poster_url(raw: str, base_url: str) -> str:
    u = html.unescape(str(raw or "").strip())
    if not u or "grey.gif" in u.lower() or "logo.png" in u.lower() or u.lower().endswith(".gif"):
        return ""
    if u.startswith("//"):
        u = "https:" + u
    return urljoin(base_url, u)


def _cat_from_path(href: str, default_cat: str) -> str:
    if default_cat:
        return default_cat
    low = href.lower()
    if "/movie/" in low:
        return "电影"
    if "/dianshiju/" in low:
        return "电视剧"
    if "/dongman/" in low:
        return "动漫"
    if "/zongyi/" in low:
        return "综艺"
    return "影视"


def _parse_rrdynb_list_html(html_text: str, base_url: str, source: CinemaSource, cat_label: str) -> list[CinemaItem]:
    """Parse both rrdynb.com homepage (`stui-vodlist__thumb`) and list/search pages (`pure-g shadow`)."""
    items: list[CinemaItem] = []
    seen_urls: set[str] = set()

    # 1. Category & Search pages: <li class="pure-g shadow">
    for m in _RRDYNB_PURE_LI_RE.finditer(html_text):
        block = m.group(1)
        hm = _ATTR_HREF_RE.search(block)
        if not hm:
            continue
        rel = html.unescape(hm.group(1).strip())
        if not rel or rel.startswith("#"):
            continue
        full_url = urljoin(base_url, rel)
        if full_url in seen_urls:
            continue

        # Poster from data-original first, else non-grey src
        poster = ""
        om = _ATTR_ORIG_RE.search(block)
        if om:
            poster = _clean_poster_url(om.group(1), base_url)
        if not poster:
            for sm in _ATTR_SRC_RE.finditer(block):
                poster = _clean_poster_url(sm.group(1), base_url)
                if poster:
                    break

        # Title from <h2>...title="..." or alt="..."
        raw_title = ""
        h2_m = re.search(r"<h2[^>]*>(.*?)</h2>", block, re.I | re.S)
        if h2_m:
            tm = _ATTR_TITLE_RE.search(h2_m.group(1))
            raw_title = _strip_html(tm.group(1)) if tm else _strip_html(h2_m.group(1))
        if not raw_title:
            am = _ATTR_ALT_RE.search(block) or _ATTR_TITLE_RE.search(block)
            if am:
                raw_title = _strip_html(am.group(1))
        if not raw_title or len(raw_title) < 2:
            continue

        # Optional brief / tags
        brief = ""
        bm = re.search(r'<p[^>]*class="[^"]*brief[^"]*"[^>]*>(.*?)</p>', block, re.I | re.S)
        if bm:
            brief = _strip_html(bm.group(1))[:360]

        seen_urls.add(full_url)
        display_title = clean_cinema_title(raw_title) or raw_title
        year = extract_year(raw_title) or extract_year(brief)
        aid_m = re.search(r"(?:aid=|/)(\d+)(?:\.html)?$", rel)
        vod_id = aid_m.group(1) if aid_m else rel
        items.append(
            CinemaItem(
                key=make_item_key(raw_title, year, vod_id),
                title=display_title,
                source_id=source.id,
                source_name=source.name,
                vod_id=vod_id,
                poster_url=poster,
                year=year,
                category=_cat_from_path(rel, cat_label),
                remarks="人人片单",
                summary=brief,
                detail_url=full_url,
            )
        )

    # 2. Homepage `/index.html`: <a class="stui-vodlist__thumb lazyload" href="..." title="..." data-original="...">
    if not items:
        for m in _RRDYNB_HOME_THUMB_RE.finditer(html_text):
            tag = m.group(0)
            hm = _ATTR_HREF_RE.search(tag)
            tm = _ATTR_TITLE_RE.search(tag)
            if not hm or not tm:
                continue
            rel = html.unescape(hm.group(1).strip())
            full_url = urljoin(base_url, rel)
            if full_url in seen_urls:
                continue
            raw_title = _strip_html(tm.group(1))
            if not raw_title or len(raw_title) < 2:
                continue
            poster = ""
            om = _ATTR_ORIG_RE.search(tag)
            if om:
                poster = _clean_poster_url(om.group(1), base_url)
            if not poster:
                bg_m = re.search(r'url\(["\']?\s*(https?://[^"\')\s]+)', tag, re.I)
                if bg_m:
                    poster = _clean_poster_url(bg_m.group(1), base_url)

            seen_urls.add(full_url)
            display_title = clean_cinema_title(raw_title) or raw_title
            year = extract_year(raw_title)
            aid_m = re.search(r"(?:aid=|/)(\d+)(?:\.html)?$", rel)
            vod_id = aid_m.group(1) if aid_m else rel
            items.append(
                CinemaItem(
                    key=make_item_key(raw_title, year, vod_id),
                    title=display_title,
                    source_id=source.id,
                    source_name=source.name,
                    vod_id=vod_id,
                    poster_url=poster,
                    year=year,
                    category=_cat_from_path(rel, cat_label),
                    remarks="人人片单",
                    detail_url=full_url,
                )
            )
    return items[:48]


class RrdynbSiteAdapter(CinemaSiteAdapter):
    """Adapter for https://www.rrdynb.com (movies, TV, anime, classic films & search)."""

    kind = "rrdynb_catalog"
    _CAT_TYPE_IDS: dict[str, int] = {
        "movie": 2,
        "dianshiju": 6,
        "zongyi": 10,
        "dongman": 13,
    }
    _CAT_LABELS: dict[str, str] = {
        "movie": "电影",
        "dianshiju": "电视剧",
        "zongyi": "综艺",
        "dongman": "动漫",
    }

    def fetch_catalog(
        self,
        *,
        category: str = "",
        page: int = 1,
        keyword: str = "",
        proxy: str | None = None,
        timeout: float = 12.0,
        stop=None,
    ) -> tuple[list[CinemaItem], list[CinemaCategory]]:
        _check_stop(stop)
        ok_ep, why_ep = validate_cinema_endpoint(self.source.endpoint)
        if not ok_ep:
            raise ValueError(why_ep)
        base = self.source.endpoint.rstrip("/") + "/"
        sess, hdrs, _close = _make_session(self.source, proxy=proxy)
        cat = str(category or "all").strip()
        pg = max(1, int(page))
        if keyword.strip():
            url = urljoin(base, f"/plus/search.php?q={quote(keyword.strip())}&pagesize=20")
            cat_label = ""
        elif cat in self._CAT_LABELS:
            tid = self._CAT_TYPE_IDS[cat]
            url = urljoin(base, f"/{cat}/list_{tid}_{pg}.html" if pg > 1 else f"/{cat}/")
            cat_label = self._CAT_LABELS[cat]
        else:
            url = urljoin(base, "/index.html")
            cat_label = ""
        r = sess.get(url, headers=hdrs, timeout=timeout, stream=True)
        try:
            raw = _read_bounded(r)
            text = decode_html_bytes(raw, r.headers.get("Content-Type", ""), r.encoding)
        finally:
            r.close()
        if cat in self._CAT_TYPE_IDS and pg == 1:
            pm = _RRDYNB_LIST_PAGE_RE.search(text)
            if pm:
                try:
                    self._CAT_TYPE_IDS[cat] = int(pm.group(2))
                except ValueError:
                    pass
        items = _parse_rrdynb_list_html(text, base, self.source, cat_label)
        return items, list(_RRDYNB_CATEGORIES)

    def fetch_detail(
        self,
        item: CinemaItem,
        *,
        proxy: str | None = None,
        timeout: float = 12.0,
        stop=None,
    ) -> CinemaItem:
        if not item.detail_url:
            return item
        _check_stop(stop)
        sess, hdrs, _close = _make_session(self.source, proxy=proxy)
        r = sess.get(item.detail_url, headers=hdrs, timeout=timeout, stream=True)
        try:
            raw = _read_bounded(r)
            text = decode_html_bytes(raw, r.headers.get("Content-Type", ""), r.encoding)
        finally:
            r.close()
        pan_links: list[str] = []
        for u in _PAN_LINK_RE.findall(text):
            u_clean = html.unescape(u.strip().rstrip(".,;"))
            if "pan.baidu.com/download" in u_clean:
                continue
            if u_clean not in pan_links:
                pan_links.append(u_clean)
        poster = item.poster_url
        if not poster:
            for sm in _ATTR_ORIG_RE.finditer(text):
                poster = _clean_poster_url(sm.group(1), item.detail_url)
                if poster:
                    break
        if not poster:
            for sm in _ATTR_SRC_RE.finditer(text):
                cand = _clean_poster_url(sm.group(1), item.detail_url)
                if cand and cand.startswith(("http://", "https://")) and "pipi.cn" in cand:
                    poster = cand
                    break
        desc = item.summary
        dm = re.search(r'<meta[^>]+name="description"[^>]+content="([^"]+)"', text, re.I)
        if dm and not desc:
            desc = clean_cinema_summary(_strip_html(dm.group(1)))
        return replace(item, poster_url=poster, summary=desc, download_links=tuple(pan_links[:12]))


# --------------------------------------------------------------------------- Adapter 2: Standard MacCMS v10 JSON
def _maccms_url(endpoint: str, params: dict[str, str]) -> str:
    base = str(endpoint or "").strip()
    sep = "&" if "?" in base else "?"
    qs = "&".join(f"{quote(str(k))}={quote(str(v))}" for k, v in params.items() if str(v) != "")
    return f"{base}{sep}{qs}" if qs else base


def _maccms_item_from_dict(row: dict, source: CinemaSource) -> CinemaItem | None:
    if not isinstance(row, dict):
        return None
    title = _strip_html(str(row.get("vod_name") or ""))
    if not title:
        return None
    cat_name = _strip_html(str(row.get("type_name") or ""))
    if any(bad in cat_name for bad in _ADULT_CATEGORY_WORDS):
        return None
    vod_id = str(row.get("vod_id") or "").strip()
    year = extract_year(str(row.get("vod_year") or "")) or extract_year(title)
    poster = str(row.get("vod_pic") or "").strip()
    if poster.startswith("//"):
        poster = "https:" + poster
    if poster and not validate_cinema_endpoint(poster)[0]:
        poster = ""
    remarks = _strip_html(str(row.get("vod_remarks") or ""))
    raw_routes = parse_maccms_play_urls(
        str(row.get("vod_play_from") or ""),
        str(row.get("vod_play_url") or ""),
        source_id=source.id,
        source_name=source.name,
        remarks=remarks,
    )
    routes: list[PlayRoute] = []
    for rt in raw_routes:
        safe_eps = tuple(
            ep
            for ep in rt.episodes
            if validate_cinema_endpoint(ep.url)[0] and not is_dead_stream_url(ep.url)
        )
        if safe_eps:
            routes.append(replace(rt, episodes=safe_eps) if len(safe_eps) != len(rt.episodes) else rt)
    lat = get_source_latency_ms(source.id)
    if lat > 0 and routes:
        routes = [replace(r, latency_ms=lat) for r in routes]
    return CinemaItem(
        key=make_item_key(title, year, vod_id),
        title=title,
        source_id=source.id,
        source_name=source.name,
        vod_id=vod_id,
        poster_url=poster,
        year=year,
        area=_strip_html(str(row.get("vod_area") or "")),
        category=cat_name,
        remarks=remarks,
        actor=_strip_html(str(row.get("vod_actor") or "")),
        director=_strip_html(str(row.get("vod_director") or "")),
        summary=clean_cinema_summary(_strip_html(str(row.get("vod_content") or row.get("vod_blurb") or ""))),
        detail_url=_maccms_url(source.endpoint, {"ac": "detail", "ids": vod_id}) if vod_id else "",
        routes=tuple(routes),
    )


class MacCmsSiteAdapter(CinemaSiteAdapter):
    """Standard AppleCMS / MacCMS v10 JSON VOD adapter (direct login-free m3u8/mp4)."""

    kind = "maccms_json"

    def fetch_catalog(
        self,
        *,
        category: str = "",
        page: int = 1,
        keyword: str = "",
        proxy: str | None = None,
        timeout: float = 10.0,
        stop=None,
    ) -> tuple[list[CinemaItem], list[CinemaCategory]]:
        _check_stop(stop)
        ok_ep, why_ep = validate_cinema_endpoint(self.source.endpoint)
        if not ok_ep:
            raise ValueError(why_ep)
        if keyword.strip() and not is_search_supported(self.source.id):
            return [], []
        sess, hdrs, _close = _make_session(self.source, proxy=proxy)
        cats: list[CinemaCategory] = []
        if not keyword and page == 1 and not category:
            try:
                r_cat = sess.get(_maccms_url(self.source.endpoint, {"ac": "list", "pg": "1"}), headers=hdrs, timeout=timeout, stream=True)
                try:
                    raw_cat = _read_bounded(r_cat)
                    j_cat = json.loads(decode_html_bytes(raw_cat, r_cat.headers.get("Content-Type", ""), r_cat.encoding))
                finally:
                    r_cat.close()
                cats.append(CinemaCategory("all", "全部最新", self.source.id))
                for c in j_cat.get("class") or ():
                    if isinstance(c, dict) and c.get("type_id") is not None and c.get("type_name"):
                        cname = _strip_html(str(c["type_name"]))
                        if cname and not any(bad in cname for bad in _ADULT_CATEGORY_WORDS):
                            cats.append(CinemaCategory(str(c["type_id"]), cname, self.source.id))
            except Exception:
                cats = []

        params: dict[str, str] = {"ac": "detail", "pg": str(max(1, int(page)))}
        kw_clean = keyword.strip()
        if kw_clean:
            params["wd"] = kw_clean
        elif category and category != "all":
            params["t"] = category
        t0 = time.monotonic()
        try:
            r = sess.get(_maccms_url(self.source.endpoint, params), headers=hdrs, timeout=timeout, stream=True)
            try:
                if r.status_code in (403, 429, 503):
                    if kw_clean and r.status_code == 403 and get_source_health(self.source.id).get("ok_cnt", 0.0) > 0:
                        mark_search_unsupported(self.source.id)
                        return [], cats
                    raise RuntimeError(f"片源返回 HTTP {r.status_code}")
                if r.status_code >= 400:
                    raise RuntimeError(f"片源返回 HTTP {r.status_code}")
                raw = _read_bounded(r)
                ctype = r.headers.get("Content-Type", "")
                txt = decode_html_bytes(raw, ctype, r.encoding)
            finally:
                r.close()
            if kw_clean and any(hint in txt[:120] for hint in _SEARCH_DISABLED_HINTS):
                mark_search_unsupported(self.source.id)
                return [], cats
            data = validate_maccms_json_payload(txt, content_type=ctype)
            record_source_health(self.source.id, ok=True, latency_ms=int((time.monotonic() - t0) * 1000))
        except MalformedUpstreamError:
            record_source_health(
                self.source.id,
                ok=False,
                latency_ms=int((time.monotonic() - t0) * 1000),
                malformed=True,
            )
            raise
        except Exception:
            record_source_health(self.source.id, ok=False, latency_ms=int((time.monotonic() - t0) * 1000))
            raise
        items: list[CinemaItem] = []
        for row in data.get("list") or ():
            it = _maccms_item_from_dict(row, self.source)
            if it is not None and it.playable:
                items.append(it)
        return items, cats

    def fetch_detail(
        self,
        item: CinemaItem,
        *,
        proxy: str | None = None,
        timeout: float = 10.0,
        stop=None,
    ) -> CinemaItem:
        if item.playable or not item.vod_id:
            return item
        _check_stop(stop)
        sess, hdrs, _close = _make_session(self.source, proxy=proxy)
        t0 = time.monotonic()
        try:
            r = sess.get(_maccms_url(self.source.endpoint, {"ac": "detail", "ids": item.vod_id}), headers=hdrs, timeout=timeout, stream=True)
            try:
                if r.status_code >= 400:
                    raise RuntimeError(f"片源返回 HTTP {r.status_code}")
                raw = _read_bounded(r)
                ctype = r.headers.get("Content-Type", "")
                txt = decode_html_bytes(raw, ctype, r.encoding)
            finally:
                r.close()
            data = validate_maccms_json_payload(txt, content_type=ctype)
        except MalformedUpstreamError:
            record_source_health(
                self.source.id,
                ok=False,
                latency_ms=int((time.monotonic() - t0) * 1000),
                malformed=True,
            )
            raise
        rows = data.get("list") or ()
        if rows:
            parsed = _maccms_item_from_dict(rows[0], self.source)
            if parsed is not None:
                return parsed
        return item


# --------------------------------------------------------------------------- Adapter 2b: Standard MacCMS v10 XML (XXE-Safe)
def _make_safe_xml_parser() -> ET.XMLParser:
    """Create an ElementTree XMLParser with DTD, parameter-entity & external-entity declarations hard-disabled."""
    parser = ET.XMLParser()
    exp = getattr(parser, "parser", None)
    if exp is not None:

        def _deny_dtd_or_entity(*_args) -> None:
            raise ValueError("安全拦截：禁止 XML DTD 或外部实体声明 (XXE)")

        exp.StartDoctypeDeclHandler = _deny_dtd_or_entity
        exp.EntityDeclHandler = _deny_dtd_or_entity
        exp.UnparsedEntityDeclHandler = _deny_dtd_or_entity
        exp.ExternalEntityRefHandler = _deny_dtd_or_entity
        if hasattr(exp, "SetParamEntityParsing"):
            exp.SetParamEntityParsing(0)
    return parser


def _local_xml_tag(tag: str) -> str:
    raw = str(tag or "")
    return raw.rsplit("}", 1)[-1].lower() if "}" in raw else raw.lower()


def _xml_child_text(elem: ET.Element, tag_name: str) -> str:
    want = tag_name.lower()
    for ch in elem:
        if _local_xml_tag(ch.tag) == want:
            return str(ch.text or "").strip()
    return ""


def parse_maccms_xml(xml_text: str, source: CinemaSource) -> tuple[list[CinemaItem], list[CinemaCategory]]:
    """Safely parse MacCMS v10 ``<rss><list><video>`` & ``<dl><dd flag="...">`` XML into CinemaItem & CinemaCategory models."""
    raw = str(xml_text or "").lstrip("\ufeff").strip()
    if not raw:
        raise ValueError("片源返回空 XML")
    if len(raw.encode("utf-8", errors="ignore")) > _MAX_RESP_BYTES:
        raise ValueError("XML 响应超过安全大小上限")
    if _XML_FORBIDDEN_DECL_RE.search(raw):
        raise ValueError("安全拦截：禁止包含 DOCTYPE 或 ENTITY 声明的 XML 载荷")
    sanitized = _XML_ILLEGAL_CTRL_RE.sub("", raw)
    try:
        root = ET.fromstring(sanitized, parser=_make_safe_xml_parser())
    except ET.ParseError as exc:
        raise ValueError(f"片源未返回标准 MacCMS XML：{exc}") from exc

    root_tag = _local_xml_tag(root.tag)
    if root_tag not in ("rss", "list"):
        raise ValueError(f"不支持的 XML 根节点：{root_tag}")

    cats: list[CinemaCategory] = []
    class_el = next((ch for ch in root if _local_xml_tag(ch.tag) == "class"), None)
    if class_el is not None:
        cats.append(CinemaCategory("all", "全部最新", source.id))
        for ty in class_el:
            if _local_xml_tag(ty.tag) != "ty":
                continue
            tid = str(ty.attrib.get("id") or "").strip()
            cname = _strip_html(str(ty.text or ""))
            if tid and cname and not any(bad in cname for bad in _ADULT_CATEGORY_WORDS):
                cats.append(CinemaCategory(tid, cname, source.id))

    list_el = root if root_tag == "list" else next((ch for ch in root if _local_xml_tag(ch.tag) == "list"), None)
    video_container = list_el if list_el is not None else root
    items: list[CinemaItem] = []
    for vid_el in video_container:
        if _local_xml_tag(vid_el.tag) != "video":
            continue
        play_flags: list[str] = []
        play_groups: list[str] = []
        dl_el = next((ch for ch in vid_el if _local_xml_tag(ch.tag) == "dl"), None)
        dd_parent = dl_el if dl_el is not None else vid_el
        for dd_el in dd_parent:
            if _local_xml_tag(dd_el.tag) != "dd":
                continue
            body = str(dd_el.text or "").strip()
            if not body:
                continue
            play_flags.append(str(dd_el.attrib.get("flag") or "").strip())
            play_groups.append(body)
        row = {
            "vod_id": _xml_child_text(vid_el, "id"),
            "vod_name": _xml_child_text(vid_el, "name"),
            "type_name": _xml_child_text(vid_el, "type"),
            "vod_pic": _xml_child_text(vid_el, "pic"),
            "vod_area": _xml_child_text(vid_el, "area"),
            "vod_year": _xml_child_text(vid_el, "year"),
            "vod_remarks": _xml_child_text(vid_el, "note"),
            "vod_actor": _xml_child_text(vid_el, "actor"),
            "vod_director": _xml_child_text(vid_el, "director"),
            "vod_content": _xml_child_text(vid_el, "des"),
            "vod_play_from": "$$$".join(play_flags),
            "vod_play_url": "$$$".join(play_groups),
        }
        it = _maccms_item_from_dict(row, source)
        if it is not None:
            items.append(it)
    return items, cats


class MacCmsXmlSiteAdapter(CinemaSiteAdapter):
    """Standard AppleCMS / MacCMS v10 XML VOD adapter (XXE-hardened, direct login-free m3u8/mp4)."""

    kind = "maccms_xml"

    def fetch_catalog(
        self,
        *,
        category: str = "",
        page: int = 1,
        keyword: str = "",
        proxy: str | None = None,
        timeout: float = 10.0,
        stop=None,
    ) -> tuple[list[CinemaItem], list[CinemaCategory]]:
        _check_stop(stop)
        ok_ep, why_ep = validate_cinema_endpoint(self.source.endpoint)
        if not ok_ep:
            raise ValueError(why_ep)
        if keyword.strip() and not is_search_supported(self.source.id):
            return [], []
        sess, hdrs, _close = _make_session(self.source, proxy=proxy)
        cats: list[CinemaCategory] = []
        if not keyword and page == 1 and not category:
            try:
                r_cat = sess.get(
                    _maccms_url(self.source.endpoint, {"ac": "list", "pg": "1"}),
                    headers=hdrs,
                    timeout=timeout,
                    stream=True,
                )
                try:
                    raw_cat = _read_bounded(r_cat)
                    txt_cat = decode_html_bytes(raw_cat, r_cat.headers.get("Content-Type", ""), r_cat.encoding)
                finally:
                    r_cat.close()
                _list_items, cats = parse_maccms_xml(txt_cat, self.source)
            except Exception:
                cats = []

        params: dict[str, str] = {"ac": "detail", "pg": str(max(1, int(page)))}
        kw_clean = keyword.strip()
        if kw_clean:
            params["wd"] = kw_clean
        elif category and category != "all":
            params["t"] = category
        t0 = time.monotonic()
        try:
            r = sess.get(_maccms_url(self.source.endpoint, params), headers=hdrs, timeout=timeout, stream=True)
            try:
                if r.status_code in (403, 429, 503):
                    if kw_clean and r.status_code == 403 and get_source_health(self.source.id).get("ok_cnt", 0.0) > 0:
                        mark_search_unsupported(self.source.id)
                        return [], cats
                    raise RuntimeError(f"片源返回 HTTP {r.status_code}")
                if r.status_code >= 400:
                    raise RuntimeError(f"片源返回 HTTP {r.status_code}")
                raw = _read_bounded(r)
                txt = decode_html_bytes(raw, r.headers.get("Content-Type", ""), r.encoding)
            finally:
                r.close()
            if kw_clean and any(hint in txt[:120] for hint in _SEARCH_DISABLED_HINTS):
                mark_search_unsupported(self.source.id)
                return [], cats
            parsed_items, detail_cats = parse_maccms_xml(txt, self.source)
            if not cats and detail_cats:
                cats = detail_cats
            # Fallback for legacy MacCMS XML endpoints expecting ac=videolist when ac=detail omitted <dl>
            if parsed_items and not any(it.playable for it in parsed_items):
                alt_params = {**params, "ac": "videolist"}
                r_alt = sess.get(_maccms_url(self.source.endpoint, alt_params), headers=hdrs, timeout=timeout, stream=True)
                try:
                    if r_alt.status_code >= 400:
                        raise RuntimeError(f"片源返回 HTTP {r_alt.status_code}")
                    raw_alt = _read_bounded(r_alt)
                    txt_alt = decode_html_bytes(raw_alt, r_alt.headers.get("Content-Type", ""), r_alt.encoding)
                finally:
                    r_alt.close()
                alt_items, alt_cats = parse_maccms_xml(txt_alt, self.source)
                if any(it.playable for it in alt_items):
                    parsed_items = alt_items
                if not cats and alt_cats:
                    cats = alt_cats
            record_source_health(self.source.id, ok=True, latency_ms=int((time.monotonic() - t0) * 1000))
        except ValueError:
            record_source_health(
                self.source.id,
                ok=False,
                latency_ms=int((time.monotonic() - t0) * 1000),
                malformed=True,
            )
            raise
        except Exception:
            record_source_health(self.source.id, ok=False, latency_ms=int((time.monotonic() - t0) * 1000))
            raise
        return [it for it in parsed_items if it.playable], cats

    def fetch_detail(
        self,
        item: CinemaItem,
        *,
        proxy: str | None = None,
        timeout: float = 10.0,
        stop=None,
    ) -> CinemaItem:
        if item.playable or not item.vod_id:
            return item
        _check_stop(stop)
        sess, hdrs, _close = _make_session(self.source, proxy=proxy)
        t0 = time.monotonic()
        for ac_mode in ("detail", "videolist"):
            r = sess.get(
                _maccms_url(self.source.endpoint, {"ac": ac_mode, "ids": item.vod_id}),
                headers=hdrs,
                timeout=timeout,
                stream=True,
            )
            try:
                if r.status_code >= 400:
                    raise RuntimeError(f"片源返回 HTTP {r.status_code}")
                raw = _read_bounded(r)
                txt = decode_html_bytes(raw, r.headers.get("Content-Type", ""), r.encoding)
            finally:
                r.close()
            try:
                rows, _cats = parse_maccms_xml(txt, self.source)
            except ValueError:
                record_source_health(
                    self.source.id,
                    ok=False,
                    latency_ms=int((time.monotonic() - t0) * 1000),
                    malformed=True,
                )
                raise
            if rows and rows[0].playable:
                return rows[0]
            if rows and ac_mode == "videolist":
                return rows[0]
        return item


# --------------------------------------------------------------------------- Adapter 3: M3U Playlist
_M3U_ATTR_RE = re.compile(r'([a-zA-Z0-9_-]+)="([^"]*)"')


def parse_m3u_playlist(
    text: str,
    source: CinemaSource,
    *,
    keyword: str = "",
    category: str = "",
) -> tuple[list[CinemaItem], list[CinemaCategory]]:
    lines = [ln.strip() for ln in str(text or "").splitlines() if ln.strip()]
    items: list[CinemaItem] = []
    cats_map: dict[str, CinemaCategory] = {}
    kw_low = keyword.strip().lower()
    cat_want = category.strip()

    cur_title = ""
    cur_logo = ""
    cur_group = "默认播单"
    for ln in lines:
        if ln.startswith("#EXTINF"):
            attrs = dict(_M3U_ATTR_RE.findall(ln))
            cur_logo = attrs.get("tvg-logo", "").strip()
            cur_group = attrs.get("group-title", "").strip() or "默认播单"
            cur_title = ln.rsplit(",", 1)[-1].strip() if "," in ln else attrs.get("tvg-name", "").strip()
        elif not ln.startswith("#") and is_direct_stream_url(ln) and validate_cinema_endpoint(ln)[0]:
            title = cur_title or ln.rsplit("/", 1)[-1]
            grp = cur_group or "默认播单"
            if any(bad in grp or bad in title for bad in _ADULT_CATEGORY_WORDS):
                cur_title = ""
                cur_logo = ""
                continue
            cats_map.setdefault(grp, CinemaCategory(grp, grp, source.id))
            if (not kw_low or kw_low in title.lower() or kw_low in grp.lower()) and (
                not cat_want or cat_want in ("all", grp)
            ):
                ep = PlayEpisode(name="播放", url=ln, index=0)
                rt = PlayRoute(name=f"{source.name} · 直链", source_id=source.id, source_name=source.name, episodes=(ep,))
                items.append(
                    CinemaItem(
                        key=make_item_key(title, "", f"{source.id}_{len(items)}"),
                        title=title,
                        source_id=source.id,
                        source_name=source.name,
                        vod_id=str(len(items)),
                        poster_url=cur_logo,
                        category=grp,
                        remarks="M3U 免登直链",
                        routes=(rt,),
                    )
                )
            cur_title = ""
            cur_logo = ""
    return items[:120], list(cats_map.values())


class M3uSiteAdapter(CinemaSiteAdapter):
    kind = "m3u_playlist"

    def fetch_catalog(
        self,
        *,
        category: str = "",
        page: int = 1,
        keyword: str = "",
        proxy: str | None = None,
        timeout: float = 12.0,
        stop=None,
    ) -> tuple[list[CinemaItem], list[CinemaCategory]]:
        _check_stop(stop)
        ok_ep, why_ep = validate_cinema_endpoint(self.source.endpoint)
        if not ok_ep:
            raise ValueError(why_ep)
        sess, hdrs, _close = _make_session(self.source, proxy=proxy)
        r = sess.get(self.source.endpoint, headers=hdrs, timeout=timeout, stream=True)
        try:
            raw = _read_bounded(r)
            text = decode_html_bytes(raw, r.headers.get("Content-Type", ""), r.encoding)
        finally:
            r.close()
        return parse_m3u_playlist(text, self.source, keyword=keyword, category=category)


# --------------------------------------------------------------------------- Adapter 4: Internet Archive Open Cinema
_ARCHIVE_CATEGORIES: tuple[CinemaCategory, ...] = (
    CinemaCategory("all", "热门经典", "archive_public_cinema"),
    CinemaCategory("feature_films", "经典电影", "archive_public_cinema"),
    CinemaCategory("sci_fi_horror", "科幻 / 悬疑", "archive_public_cinema"),
    CinemaCategory("animationandcartoons", "经典动画", "archive_public_cinema"),
    CinemaCategory("classic_tv", "经典剧集", "archive_public_cinema"),
    CinemaCategory("documentaries", "纪录片", "archive_public_cinema"),
)


class ArchiveOpenSiteAdapter(CinemaSiteAdapter):
    kind = "archive_open"

    def fetch_catalog(
        self,
        *,
        category: str = "",
        page: int = 1,
        keyword: str = "",
        proxy: str | None = None,
        timeout: float = 12.0,
        stop=None,
    ) -> tuple[list[CinemaItem], list[CinemaCategory]]:
        _check_stop(stop)
        ok_ep, why_ep = validate_cinema_endpoint(self.source.endpoint)
        if not ok_ep:
            raise ValueError(why_ep)
        sess, hdrs, _close = _make_session(self.source, proxy=proxy)
        q_parts = ["mediatype:movies", "format:(MPEG4 OR h.264)"]
        cat = str(category or "").strip()
        if cat and cat != "all":
            q_parts.append(f"collection:{cat}")
        else:
            q_parts.append("collection:(feature_films OR sci_fi_horror OR animationandcartoons OR classic_tv)")
        if keyword.strip():
            safe_kw = re.sub(r'["():]', " ", keyword.strip())
            q_parts.append(f'(title:("{safe_kw}") OR description:("{safe_kw}"))')
        params = [
            ("q", " AND ".join(q_parts)),
            ("fl[]", "identifier"),
            ("fl[]", "title"),
            ("fl[]", "year"),
            ("fl[]", "description"),
            ("fl[]", "creator"),
            ("fl[]", "downloads"),
            ("sort[]", "downloads desc"),
            ("rows", "24"),
            ("page", str(max(1, int(page)))),
            ("output", "json"),
        ]
        r = sess.get(self.source.endpoint, headers=hdrs, params=params, timeout=timeout, stream=True)
        try:
            raw = _read_bounded(r)
        finally:
            r.close()
        data = json.loads(raw.decode("utf-8", errors="replace"))
        docs = (data.get("response") or {}).get("docs") or ()
        out: list[CinemaItem] = []
        for doc in docs:
            ident = str(doc.get("identifier") or "").strip()
            if not ident:
                continue
            title_val = doc.get("title")
            title = str(title_val[0] if isinstance(title_val, list) and title_val else title_val or ident).strip()
            desc_val = doc.get("description")
            desc = _strip_html(str(desc_val[0] if isinstance(desc_val, list) and desc_val else desc_val or ""))[:500]
            year = extract_year(str(doc.get("year") or "")) or extract_year(title)
            creator_val = doc.get("creator")
            director = str(creator_val[0] if isinstance(creator_val, list) and creator_val else creator_val or "").strip()
            out.append(
                CinemaItem(
                    key=make_item_key(title, year, ident),
                    title=title,
                    source_id=self.source.id,
                    source_name=self.source.name,
                    vod_id=ident,
                    poster_url=f"https://archive.org/services/img/{quote(ident)}",
                    year=year,
                    category="公版影视",
                    remarks="公版免费 MP4",
                    director=director,
                    summary=desc,
                    detail_url=f"https://archive.org/details/{quote(ident)}",
                )
            )
        return out, list(_ARCHIVE_CATEGORIES)

    def fetch_detail(
        self,
        item: CinemaItem,
        *,
        proxy: str | None = None,
        timeout: float = 12.0,
        stop=None,
    ) -> CinemaItem:
        if item.playable or not item.vod_id:
            return item
        _check_stop(stop)
        sess, hdrs, _close = _make_session(self.source, proxy=proxy)
        r = sess.get(f"https://archive.org/metadata/{quote(item.vod_id)}", headers=hdrs, timeout=timeout, stream=True)
        try:
            raw = _read_bounded(r)
        finally:
            r.close()
        meta = json.loads(raw.decode("utf-8", errors="replace"))
        files = meta.get("files") or ()
        mp4s: list[tuple[int, str, str]] = []
        for f in files:
            if not isinstance(f, dict):
                continue
            name = str(f.get("name") or "").strip()
            low = name.lower()
            if not low.endswith((".mp4", ".m4v", ".webm")):
                continue
            prio = 0 if low.endswith(".mp4") and "512kb" not in low else 1
            url = f"https://archive.org/download/{quote(item.vod_id)}/{quote(name, safe='/')}"
            mp4s.append((prio, name, url))
        mp4s.sort(key=lambda x: (x[0], x[1]))
        episodes = tuple(
            PlayEpisode(name=f"正片 {i + 1}" if len(mp4s) > 1 else "高清正片", url=u, index=i)
            for i, (_p, _n, u) in enumerate(mp4s[:24])
        )
        routes = (
            PlayRoute(
                name="Internet Archive 公版直链",
                source_id=self.source.id,
                source_name=self.source.name,
                episodes=episodes,
                is_direct_stream=True,
            ),
        ) if episodes else ()
        return replace(item, routes=routes)


# --------------------------------------------------------------------------- Adapter 5: Instant Hot Aggregator
_HOT_AGG_CATEGORIES: tuple[CinemaCategory, ...] = (
    CinemaCategory("all", "全网热播", "hot_aggregator"),
    CinemaCategory("movie", "热门电影", "hot_aggregator"),
    CinemaCategory("tv", "热播剧集", "hot_aggregator"),
    CinemaCategory("anime", "新番动漫", "hot_aggregator"),
    CinemaCategory("variety", "热门综艺", "hot_aggregator"),
)
_HOT_CAT_KEYWORDS: dict[str, tuple[str, ...]] = {
    "movie": ("电影", "动作", "喜剧", "爱情", "科幻", "恐怖", "剧情", "战争", "犯罪", "悬疑", "动画片"),
    "tv": ("剧", "国产", "港台", "日韩", "欧美", "连续剧", "短剧"),
    "anime": ("动漫", "番剧", "日漫", "国漫", "动画"),
    "variety": ("综艺", "真人秀", "晚会", "脱口秀"),
}


class HotAggregatorSiteAdapter(CinemaSiteAdapter):
    """Sub-second multi-source aggregator that streams directly playable 1080P cards from top healthy VODs."""

    kind = "hot_aggregator"

    def fetch_catalog(
        self,
        *,
        category: str = "",
        page: int = 1,
        keyword: str = "",
        proxy: str | None = None,
        timeout: float = 8.0,
        stop=None,
    ) -> tuple[list[CinemaItem], list[CinemaCategory]]:
        # Single-source fallback when called directly; full multi-source mode runs in fetch_playable_catalog_page
        target_kind = "maccms_xml" if "/at/xml" in self.source.endpoint.lower() else "maccms_json"
        fallback = replace(self.source, kind=target_kind)
        adapter_cls = MacCmsXmlSiteAdapter if target_kind == "maccms_xml" else MacCmsSiteAdapter
        items, _c = adapter_cls(fallback).fetch_catalog(
            category="",
            page=page,
            keyword=keyword,
            proxy=proxy,
            timeout=timeout,
            stop=stop,
        )
        return _filter_hot_category(items, category), list(_HOT_AGG_CATEGORIES)


def _filter_hot_category(items: list[CinemaItem], category: str) -> list[CinemaItem]:
    cat = str(category or "all").strip()
    if not cat or cat == "all" or cat not in _HOT_CAT_KEYWORDS:
        return items
    kws = _HOT_CAT_KEYWORDS[cat]
    matched = [it for it in items if any(k in (it.category or "") for k in kws)]
    return matched


# Register built-in site adapters
register_site_adapter(RrdynbSiteAdapter.kind, RrdynbSiteAdapter)
register_site_adapter(HotAggregatorSiteAdapter.kind, HotAggregatorSiteAdapter)
register_site_adapter(MacCmsSiteAdapter.kind, MacCmsSiteAdapter)
register_site_adapter(MacCmsXmlSiteAdapter.kind, MacCmsXmlSiteAdapter)
register_site_adapter(M3uSiteAdapter.kind, M3uSiteAdapter)
register_site_adapter(ArchiveOpenSiteAdapter.kind, ArchiveOpenSiteAdapter)


# --------------------------------------------------------------------------- Playability Engine & Hard Gate
_MAX_STREAM_REDIRECT_HOPS = 5
_STREAM_REDIRECT_STATUSES = (301, 302, 303, 307, 308)


def _is_m3u8_url_hint(target_url: str) -> bool:
    sp = urlsplit(target_url)
    return ".m3u8" in sp.path.lower() or "m3u8" in sp.query.lower()


def _validate_stream_response_urls(resp: Any, fallback_url: str) -> tuple[bool, str]:
    """Validate every redirect hop in ``resp.history`` and ``resp.url`` against ``validate_cinema_endpoint``."""
    for hop_resp in getattr(resp, "history", None) or ():
        hop_url = str(getattr(hop_resp, "url", "") or "").strip()
        if hop_url and not validate_cinema_endpoint(hop_url)[0]:
            return False, ""
        hop_hdrs = getattr(hop_resp, "headers", None) or {}
        if hasattr(hop_hdrs, "get"):
            hop_loc = str(hop_hdrs.get("Location") or hop_hdrs.get("location") or "").strip()
            if hop_loc:
                resolved_hop = urljoin(hop_url or fallback_url, hop_loc)
                if not validate_cinema_endpoint(resolved_hop)[0]:
                    return False, ""
    final_u = str(getattr(resp, "url", "") or "").strip() or fallback_url
    if not validate_cinema_endpoint(final_u)[0]:
        return False, ""
    return True, final_u


def _safe_stream_get(
    sess: Any,
    url: str,
    *,
    headers: dict[str, str],
    base_headers: dict[str, str] | None = None,
    timeout: Any,
    max_redirects: int = _MAX_STREAM_REDIRECT_HOPS,
) -> tuple[Any | None, str]:
    """Perform a stream GET that validates every pre-redirect target, ``history`` hop, and final ``url``."""
    cur_url = str(url or "").strip()
    if not cur_url or not validate_cinema_endpoint(cur_url)[0]:
        return None, ""
    cur_hdrs = headers
    for _hop in range(max_redirects + 1):
        try:
            resp = sess.get(cur_url, headers=cur_hdrs, timeout=timeout, stream=True, allow_redirects=False)
        except TypeError:
            resp = sess.get(cur_url, headers=cur_hdrs, timeout=timeout, stream=True)
        ok_urls, eff_url = _validate_stream_response_urls(resp, cur_url)
        if not ok_urls:
            resp.close()
            return None, ""
        status = int(getattr(resp, "status_code", 0) or 0)
        if status in _STREAM_REDIRECT_STATUSES:
            resp_hdrs = getattr(resp, "headers", None) or {}
            loc = str(resp_hdrs.get("Location") or resp_hdrs.get("location") or "").strip() if hasattr(resp_hdrs, "get") else ""
            resp.close()
            if not loc:
                return None, ""
            next_url = urljoin(eff_url, loc)
            if not validate_cinema_endpoint(next_url)[0]:
                return None, ""
            cur_url = next_url
            if base_headers is not None and _is_m3u8_url_hint(cur_url):
                cur_hdrs = dict(base_headers)
            continue
        return resp, eff_url
    return None, ""


def verify_stream_url(url: str, *, headers: dict[str, str] | None = None, proxy: str | None = None, timeout: float = 4.5) -> bool:
    """Live pooled 3-hop pre-flight check ensuring HLS master -> media playlist -> first TS segment respond cleanly."""
    if not is_direct_stream_url(url) or not validate_cinema_endpoint(url)[0]:
        return False
    sess = _get_pooled_session(proxy)
    base_hdrs = {"User-Agent": _DEFAULT_UA}
    if headers:
        base_hdrs.update(headers)
    try:
        is_m3u8_hint = _is_m3u8_url_hint(url)
        req_hdrs = dict(base_hdrs) if is_m3u8_hint else {**base_hdrs, "Range": "bytes=0-2047"}
        r, final_url = _safe_stream_get(
            sess,
            url,
            headers=req_hdrs,
            base_headers=base_hdrs,
            timeout=timeout,
        )
        if r is None:
            return False
        try:
            if r.status_code not in (200, 206):
                return False
            ctype = (r.headers.get("Content-Type") or "").lower()
            chunk = next(r.iter_content(chunk_size=12288), b"")
        finally:
            r.close()
        if is_m3u8_hint or _is_m3u8_url_hint(final_url) or "mpegurl" in ctype:
            head = chunk.decode("utf-8", errors="ignore")
            if "#EXTM3U" not in head:
                return False
            low_h = head.lower()
            if "com.apple.streamingkeydelivery" in low_h or "edef8ba9-79d6-4ace-a3c8-27dcd51d21ed" in low_h:
                return False
            media_text = head
            media_base = final_url
            # Hop 2: If master playlist, follow first child playlist
            if "#EXT-X-STREAM-INF" in head:
                child_rel = next((ln.strip() for ln in head.splitlines() if ln.strip() and not ln.strip().startswith("#")), "")
                if child_rel:
                    child_url = urljoin(final_url, child_rel)
                    if not validate_cinema_endpoint(child_url)[0]:
                        return False
                    rc, child_final_url = _safe_stream_get(
                        sess,
                        child_url,
                        headers=base_hdrs,
                        timeout=timeout,
                    )
                    if rc is None:
                        return False
                    try:
                        if rc.status_code not in (200, 206):
                            return False
                        c_chunk = next(rc.iter_content(chunk_size=12288), b"")
                        media_base = child_final_url or child_url
                    finally:
                        rc.close()
                    media_text = c_chunk.decode("utf-8", errors="ignore")
                    if "#EXTM3U" not in media_text:
                        return False
            # Hop 3: Probe first media segment so dead-CDN nodes (playlist 200, seg1 404) are rejected upfront!
            first_seg = next(
                (ln.strip() for ln in media_text.splitlines() if ln.strip() and not ln.strip().startswith("#")),
                "",
            )
            if first_seg:
                seg_url = urljoin(media_base, first_seg)
                if not validate_cinema_endpoint(seg_url)[0]:
                    return False
                rs, _seg_final_url = _safe_stream_get(
                    sess,
                    seg_url,
                    headers={**base_hdrs, "Range": "bytes=0-511"},
                    timeout=min(_timeout_scalar(timeout, 3.0), 3.0),
                )
                if rs is None:
                    return False
                try:
                    if rs.status_code not in (200, 206):
                        return False
                    s_bytes = next(rs.iter_content(chunk_size=512), b"")
                    if not s_bytes:
                        return False
                finally:
                    rs.close()
            return True
        if ctype.startswith("text/html"):
            return False
        return len(chunk) > 0
    except Exception:
        return False


def fetch_cinema_catalog(
    source: CinemaSource,
    *,
    category: str = "",
    page: int = 1,
    keyword: str = "",
    proxy: str | None = None,
    timeout: float = 12.0,
    stop=None,
) -> tuple[list[CinemaItem], list[CinemaCategory]]:
    return get_site_adapter(source).fetch_catalog(
        category=category,
        page=page,
        keyword=keyword,
        proxy=proxy,
        timeout=timeout,
        stop=stop,
    )


def fetch_cinema_detail(
    source: CinemaSource,
    item: CinemaItem,
    *,
    proxy: str | None = None,
    timeout: float = 12.0,
    stop=None,
) -> CinemaItem:
    return get_site_adapter(source).fetch_detail(item, proxy=proxy, timeout=timeout, stop=stop)


def resolver_sources_from(sources: Iterable[CinemaSource], *, for_search: bool = False) -> list[CinemaSource]:
    enabled = [
        s for s in sources
        if s.enabled
        and s.kind in _RESOLVER_VOD_KINDS
        and s.role in ("resolver", "both")
        and validate_cinema_endpoint(s.endpoint)[0]
    ]
    ranked = rank_sources_by_health(enabled)
    if for_search:
        supported = [s for s in ranked if is_search_supported(s.id)]
        if supported:
            return supported
    return ranked


def _route_quality_sort_key(rt: PlayRoute) -> tuple[int, int, int]:
    qrank, _ = detect_quality_badge(f"{rt.quality} {rt.name} {rt.episodes[0].name if rt.episodes else ''}")
    lat = rt.latency_ms if rt.latency_ms > 0 else effective_source_latency_ms(rt.source_id, default_ms=800)
    return (-lat, qrank, len(rt.episodes))


def _canonical_route_sig(rt: PlayRoute) -> str:
    """Build a canonical O(1) dedup signature for a route's first episode URL."""
    if not rt.episodes:
        return ""
    raw_u = str(rt.episodes[0].url or "").strip()
    if not raw_u:
        return ""
    try:
        sp = urlsplit(raw_u)
    except ValueError:
        return raw_u
    if sp.scheme and sp.netloc:
        host = (sp.hostname or "").rstrip(".").lower()
        try:
            port = sp.port
        except ValueError:
            port = None
        scheme_low = sp.scheme.lower()
        if (scheme_low == "http" and port == 80) or (scheme_low == "https" and port == 443):
            port = None
        netloc = f"{host}:{port}" if port else host
        path = sp.path or "/"
        return f"{netloc}{path}?{sp.query}" if sp.query else f"{netloc}{path}"
    return raw_u


def _route_rank_key(score: int, rt: PlayRoute) -> tuple[int, tuple[int, int, int], int]:
    https_pref = 1 if (rt.episodes and str(rt.episodes[0].url or "").strip().lower().startswith("https://")) else 0
    return (int(score), _route_quality_sort_key(rt), https_pref)


_SEASON_ARC_SUFFIX_RE = re.compile(
    r"(?:"
    r"[\s·:：\-—]*第\s*[一二三四五六七八九十百\d]{1,3}\s*[季部期篇卷弹辑]"
    r"|[\s·:：\-—]+(?:season|part|cour|vol\.?)\s*\d{1,2}"
    r"|[\s·:：\-—]+S0?\d{1,2}"
    r"|[\s·:：\-—]+(?:II|III|IV|V|VI|VII|VIII|IX|X)"
    r"|[\s·:：\-—]+[^\s·:：\-—]{1,12}[篇季期部卷章]"
    r"|[\s·:：\-—]+(?:完结篇|最终季|特别篇|剧场版|总集篇|前篇|后篇|上篇|下篇)"
    r")+$",
    re.I,
)


def _strip_season_arc_suffix(title: str) -> str:
    """Strip trailing season/arc/subtitle suffixes (e.g. '鬼灭之刃 柱训练篇' -> '鬼灭之刃', 'xxx 第四季' -> 'xxx')."""
    cleaned = clean_cinema_title(title)
    if not cleaned:
        return ""
    stripped = _SEASON_ARC_SUFFIX_RE.sub("", cleaned).strip(" ·:：-—/\\")
    if len(stripped) >= 2 and stripped != cleaned:
        return stripped
    return ""


def match_playable_routes(
    sources: Iterable[CinemaSource],
    title: str,
    *,
    year: str = "",
    proxy: str | None = None,
    timeout: float = 4.0,
    fast_mode: bool = False,
    stop=None,
) -> tuple[PlayRoute, ...]:
    """Match a catalog title against enabled login-free VOD resolvers ranked dynamically by health & quality.

    Uses incremental canonical-URL deduplication, parallel early-exit with straggler grace windows,
    and in-flight request coalescing so slow/dead resolvers never stall playable route discovery.
    """
    _load_disk_resolve_cache()
    resolvers = resolver_sources_from(sources, for_search=True)
    queries = extract_search_queries(title)
    if not resolvers or not queries:
        return ()

    def _ext_stopped() -> bool:
        return bool(stop is not None and (stop() if callable(stop) else stop.is_set()))

    if _ext_stopped():
        return ()

    wave1_resolvers, wave2_resolvers = partition_search_waves(resolvers, wave1_size=_WAVE1_FAST_COUNT)
    active_resolvers = wave1_resolvers if fast_mode else resolvers
    full_cache_key = f"{make_item_key(title, year)}|{','.join(sorted(s.id for s in resolvers))}"
    fast_cache_key = f"{make_item_key(title, year)}|{','.join(sorted(s.id for s in active_resolvers))}|fast"
    cache_key = fast_cache_key if fast_mode else full_cache_key
    proxy_tag = str(proxy or "")
    full_inflight_key = f"{full_cache_key}|{proxy_tag}"
    inflight_key = f"{cache_key}|{proxy_tag}"
    wall_budget = max(0.05, min(_timeout_scalar(timeout, 4.0), _CINEMA_SEARCH_WALL_BUDGET_S if fast_mode else 4.0))
    overall_deadline = time.monotonic() + wall_budget

    def _remaining_budget(floor: float = 0.0) -> float:
        return max(floor, overall_deadline - time.monotonic())

    cache_lookup_keys = (full_cache_key, fast_cache_key) if fast_mode else (full_cache_key,)
    inflight_lookup_keys = (inflight_key,) if fast_mode else (full_inflight_key,)

    while True:
        now = time.monotonic()
        wait_entry: tuple[threading.Event, list[tuple[PlayRoute, ...] | None]] | None = None
        wait_key = ""
        my_entry: tuple[threading.Event, list[tuple[PlayRoute, ...] | None]] | None = None
        with _RESOLVE_CACHE_LOCK:
            for ck in cache_lookup_keys:
                cached = _RESOLVE_CACHE.get(ck)
                if cached is not None and now - cached[0] < _RESOLVE_CACHE_TTL:
                    if cached[1] or ck == full_cache_key or fast_mode:
                        return cached[1]
            for ik in inflight_lookup_keys:
                existing = _RESOLVE_INFLIGHT.get(ik)
                if existing is not None:
                    wait_entry = existing
                    wait_key = ik
                    break
            if wait_entry is None:
                my_entry = (threading.Event(), [None])
                _RESOLVE_INFLIGHT[inflight_key] = my_entry
        if wait_entry is None:
            break
        evt, box = wait_entry
        wait_deadline = min(overall_deadline, time.monotonic() + wall_budget)
        while not evt.is_set():
            if _ext_stopped():
                return ()
            rem = wait_deadline - time.monotonic()
            if rem <= 0.0:
                break
            evt.wait(timeout=min(0.03, rem))
        if evt.is_set() and box[0] is not None:
            if box[0] or wait_key == full_inflight_key or fast_mode:
                return box[0]
        if _ext_stopped() or time.monotonic() >= wait_deadline:
            return ()

    assert my_entry is not None
    my_event, my_box = my_entry
    result: tuple[PlayRoute, ...] | None = None
    try:
        max_q = 2 if fast_mode else 3
        dedup_routes: dict[str, tuple[tuple[int, tuple[int, int, int], int], PlayRoute]] = {}
        seen_candidates: list[CinemaItem] = []

        req_timeout = _http_timeout_pair(
            timeout,
            connect_cap=_CINEMA_SEARCH_CONNECT_TIMEOUT_S,
            read_cap=_CINEMA_SEARCH_READ_TIMEOUT_S if fast_mode else max(_CINEMA_SEARCH_READ_TIMEOUT_S, _timeout_scalar(timeout, 4.0)),
        )
        target_unique = _ROUTE_MATCH_FAST_TARGET_UNIQUE if fast_mode else _ROUTE_MATCH_FULL_TARGET_UNIQUE
        grace_1_s = _ROUTE_MATCH_FAST_GRACE_1_S if fast_mode else _ROUTE_MATCH_FULL_GRACE_1_S
        grace_2_s = _ROUTE_MATCH_FAST_GRACE_2_S if fast_mode else _ROUTE_MATCH_FULL_GRACE_2_S

        def _ingest_routes(r_part: list[tuple[int, PlayRoute, str]]) -> None:
            for sc, rt, _sum in r_part:
                if not rt.episodes or is_dead_stream_url(rt.episodes[0].url):
                    continue
                sig = _canonical_route_sig(rt)
                if not sig:
                    continue
                rank = _route_rank_key(sc, rt)
                prev = dedup_routes.get(sig)
                if prev is None or rank > prev[0]:
                    dedup_routes[sig] = (rank, rt)

        def _query_one(
            src: CinemaSource,
            eff_stop,
        ) -> tuple[list[tuple[int, PlayRoute, str]], list[CinemaItem]]:
            out_r: list[tuple[int, PlayRoute, str]] = []
            cands: list[CinemaItem] = []
            for q in queries[:max_q]:
                _check_stop(eff_stop)
                t_call = time.monotonic()
                try:
                    items, _c = fetch_cinema_catalog(
                        src, keyword=q, page=1, proxy=proxy, timeout=req_timeout, stop=eff_stop
                    )
                except Exception:
                    if eff_stop():
                        break
                    continue
                call_ms = max(1, int((time.monotonic() - t_call) * 1000))
                known_lat = get_source_latency_ms(src.id) or call_ms
                for it in items:
                    if not it.playable:
                        continue
                    cands.append(it)
                    sc = title_match_score(title, it.title, target_year=year, cand_year=it.year)
                    if sc >= 60:
                        for rt in it.routes:
                            if not rt.episodes or is_dead_stream_url(rt.episodes[0].url):
                                continue
                            stamped = rt if rt.latency_ms > 0 else replace(rt, latency_ms=known_lat)
                            out_r.append((sc, stamped, it.summary))
                if out_r or eff_stop():
                    break
            return out_r, cands

        def _run_wave(
            wave_sources: list[CinemaSource],
            query_fn,
            *,
            budget_s: float,
            max_workers: int,
        ) -> None:
            if not wave_sources or _ext_stopped() or budget_s <= 0.0:
                return
            done_early = threading.Event()

            def _eff_stop() -> bool:
                return done_early.is_set() or _ext_stopped()

            hard_deadline = min(overall_deadline, time.monotonic() + max(0.05, budget_s))
            eff_deadline = hard_deadline
            pool_n = max(1, min(len(wave_sources), max_workers))
            pool = ThreadPoolExecutor(max_workers=pool_n, thread_name_prefix="og-cinema-match")
            pending = set()
            try:
                pending = {pool.submit(query_fn, s, _eff_stop) for s in wave_sources}
                while pending:
                    if _ext_stopped():
                        break
                    rem = eff_deadline - time.monotonic()
                    if rem <= 0.0:
                        break
                    done_now, pending = wait(pending, timeout=min(rem, 0.025), return_when=FIRST_COMPLETED)
                    if not done_now:
                        continue
                    for fut in done_now:
                        try:
                            res = fut.result()
                        except Exception:
                            continue
                        if isinstance(res, tuple) and len(res) == 2:
                            r_part, c_part = res
                            _ingest_routes(r_part)
                            seen_candidates.extend(c_part)
                        else:
                            _ingest_routes(res)
                    uniq_n = len(dedup_routes)
                    if uniq_n >= target_unique:
                        break
                    if uniq_n > 0:
                        grace = grace_2_s if uniq_n >= 2 else grace_1_s
                        eff_deadline = min(eff_deadline, time.monotonic() + grace)
            finally:
                done_early.set()
                for fut in pending:
                    fut.cancel()
                pool.shutdown(wait=False, cancel_futures=True)

        pool_cap = min(len(active_resolvers), _WAVE1_FAST_COUNT if fast_mode else _CINEMA_SEARCH_MAX_WORKERS)
        wave1_budget = (
            min(_remaining_budget(0.05), max(0.25, wall_budget * 0.72))
            if (fast_mode and wave2_resolvers)
            else _remaining_budget(0.05)
        )
        _run_wave(active_resolvers, _query_one, budget_s=wave1_budget, max_workers=pool_cap)

        # Automatic fast-mode failover: if Wave-1 top-6 resolvers yielded 0 routes, cascade immediately to Wave-2 slice
        rem_for_backup = _remaining_budget()
        if fast_mode and not dedup_routes and wave2_resolvers and not _ext_stopped() and rem_for_backup > 0.08:
            backup_slice = wave2_resolvers[:_WAVE1_FAST_COUNT]
            _run_wave(
                backup_slice,
                _query_one,
                budget_s=rem_for_backup,
                max_workers=min(len(backup_slice), _WAVE1_FAST_COUNT),
            )

        # Fuzzy season/arc fallback: if strict matching yields 0 routes on a seasoned anime/variety
        # title (e.g. "鬼灭之刃 柱训练篇" or "xxx 第四季"), strip the arc/season suffix and retry
        # base-title matching so curated cards play reliably.
        if not dedup_routes and not _ext_stopped():
            base_title = _strip_season_arc_suffix(title)
            if base_title:
                for it in seen_candidates:
                    sc = title_match_score(base_title, it.title)
                    if sc >= 60:
                        _ingest_routes([(sc, rt, it.summary) for rt in it.routes])
                rem_for_fuzzy = _remaining_budget()
                if not dedup_routes and base_title not in queries[:max_q] and rem_for_fuzzy > 0.08:
                    def _query_base(src: CinemaSource, eff_stop) -> list[tuple[int, PlayRoute, str]]:
                        _check_stop(eff_stop)
                        out_b: list[tuple[int, PlayRoute, str]] = []
                        try:
                            items, _c = fetch_cinema_catalog(
                                src, keyword=base_title, page=1, proxy=proxy, timeout=req_timeout, stop=eff_stop
                            )
                        except Exception:
                            return out_b
                        for it in items:
                            if not it.playable:
                                continue
                            sc = title_match_score(base_title, it.title)
                            if sc >= 60:
                                for rt in it.routes:
                                    if not rt.episodes or is_dead_stream_url(rt.episodes[0].url):
                                        continue
                                    out_b.append((sc, rt, it.summary))
                        return out_b

                    _run_wave(active_resolvers, _query_base, budget_s=rem_for_fuzzy, max_workers=pool_cap)

        ranked_final = sorted(dedup_routes.values(), key=lambda pair: pair[0], reverse=True)
        result = tuple(rt for _rk, rt in ranked_final)
        return result
    finally:
        with _RESOLVE_CACHE_LOCK:
            if result is not None and not _ext_stopped():
                my_box[0] = result
                if len(_RESOLVE_CACHE) >= 400:
                    _RESOLVE_CACHE.clear()
                _RESOLVE_CACHE[cache_key] = (time.monotonic(), result)
            if _RESOLVE_INFLIGHT.get(inflight_key) is my_entry:
                _RESOLVE_INFLIGHT.pop(inflight_key, None)
        my_event.set()


def fetch_playable_catalog_page(
    site_source: CinemaSource,
    all_sources: Iterable[CinemaSource],
    *,
    category: str = "",
    page: int = 1,
    proxy: str | None = None,
    timeout: float = 8.0,
    on_categories=None,
    on_item_resolved=None,
    on_partial=None,
    stop=None,
) -> tuple[list[CinemaItem], list[CinemaCategory], int]:
    """Fetch a catalog page from ``site_source`` and enforce the Hard Playability Gate with streaming callbacks."""
    # Instant multi-source aggregator: sub-second directly playable poster wall via Top-6 <1.0s Wave-1!
    if site_source.kind == "hot_aggregator":
        cats = list(_HOT_AGG_CATEGORIES)
        if callable(on_categories):
            try:
                on_categories(cats)
            except Exception:
                pass
        maccms_candidates = [s for s in resolver_sources_from(all_sources) if s.kind in _MACCMS_VOD_KINDS]
        vod_pool, _wave2_unused = partition_search_waves(maccms_candidates, wave1_size=_WAVE1_FAST_COUNT)
        if not vod_pool:
            return [], cats, 0
        collected: list[CinemaItem] = []
        emitted_keys: set[str] = set()
        statuses_agg: dict[str, str] = {}
        done_n = 0
        total_src = len(vod_pool)

        hot_budget = max(0.05, min(_timeout_scalar(timeout, 8.0), _CINEMA_SEARCH_WALL_BUDGET_S))
        hot_req_timeout = _http_timeout_pair(hot_budget)

        def _fetch_one(src: CinemaSource) -> tuple[CinemaSource, list[CinemaItem]]:
            _check_stop(stop)
            t_call = time.monotonic()
            its, _cs = fetch_cinema_catalog(src, category="", page=page, proxy=proxy, timeout=hot_req_timeout, stop=stop)
            call_ms = max(1, int((time.monotonic() - t_call) * 1000))
            known_lat = get_source_latency_ms(src.id) or call_ms
            filtered_its = _filter_hot_category([x for x in its if x.playable], category)
            stamped_its = [
                replace(
                    it,
                    routes=tuple(rt if rt.latency_ms > 0 else replace(rt, latency_ms=known_lat) for rt in it.routes),
                )
                for it in filtered_its
            ]
            return src, stamped_its

        pool = ThreadPoolExecutor(max_workers=len(vod_pool))
        try:
            fut_map = {pool.submit(_fetch_one, s): s for s in vod_pool}
            try:
                for fut in as_completed(fut_map, timeout=hot_budget):
                    done_n += 1
                    src_obj = fut_map[fut]
                    try:
                        src_obj, batch_its = fut.result()
                        statuses_agg[src_obj.id] = f"命中 {len(batch_its)} 条"
                    except Exception as exc:
                        batch_its = []
                        statuses_agg[src_obj.id] = f"失败：{str(exc)[:40]}"
                    collected.extend(batch_its)
                    if callable(on_item_resolved):
                        for it in batch_its:
                            k = it.key or make_item_key(it.title, it.year, it.vod_id)
                            if k not in emitted_keys:
                                emitted_keys.add(k)
                                on_item_resolved(it, done_n, total_src)
                    if batch_its and callable(on_partial):
                        snap = [it for it in merge_and_rank_cinema_items(collected) if it.playable]
                        _invoke_partial_callback(on_partial, snap[:36], done_n, total_src, statuses_agg)
            except TimeoutError:
                pass
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        merged = [it for it in merge_and_rank_cinema_items(collected) if it.playable]
        merged.sort(
            key=lambda it: (
                len(it.routes),
                1 if it.poster_url else 0,
                detect_quality_badge(f"{it.remarks} {it.routes[0].quality if it.routes else ''}")[0],
            ),
            reverse=True,
        )
        return merged[:36], cats, 0

    raw_items, cats = fetch_cinema_catalog(
        site_source,
        category=category,
        page=page,
        proxy=proxy,
        timeout=timeout,
        stop=stop,
    )
    if callable(on_categories) and cats:
        try:
            on_categories(cats)
        except Exception:
            pass

    if site_source.kind in _RESOLVER_VOD_KINDS:
        playable = [sort_item_routes_by_latency(it) for it in raw_items if it.playable]
        if callable(on_item_resolved):
            tot = len(playable)
            for idx, it in enumerate(playable, 1):
                on_item_resolved(it, idx, tot)
        if playable and callable(on_partial):
            _invoke_partial_callback(on_partial, playable, 1, 1, {site_source.id: f"命中 {len(playable)} 条"})
        return playable, cats, max(0, len(raw_items) - len(playable))

    if site_source.kind == "archive_open":
        target_slice = raw_items[:16]
        resolved_a: list[CinemaItem] = []
        done_n = 0
        pool = ThreadPoolExecutor(max_workers=6)
        try:
            futs = [
                pool.submit(
                    fetch_cinema_detail,
                    site_source,
                    it,
                    proxy=proxy,
                    timeout=_http_timeout_pair(timeout),
                    stop=stop,
                )
                for it in target_slice
            ]
            try:
                for fut in as_completed(futs, timeout=max(0.2, min(_timeout_scalar(timeout, 6.0), 4.0))):
                    done_n += 1
                    try:
                        det = fut.result()
                        if det.playable:
                            resolved_a.append(det)
                            if callable(on_item_resolved):
                                on_item_resolved(det, done_n, len(target_slice))
                        elif callable(on_item_resolved):
                            on_item_resolved(None, done_n, len(target_slice))
                    except Exception:
                        if callable(on_item_resolved):
                            on_item_resolved(None, done_n, len(target_slice))
            except TimeoutError:
                pass
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        return resolved_a, cats, max(0, len(target_slice) - len(resolved_a))

    # Catalog-only site (e.g., rrdynb.com): stream playable matches fast using dynamically ranked top resolvers
    resolvers = resolver_sources_from(all_sources, for_search=True)
    if not resolvers:
        return [], cats, len(raw_items)

    # Cap per-page batch to 24 items for snappy loading
    batch = raw_items[:24]
    total_n = len(batch)
    resolved_map: dict[int, CinemaItem] = {}

    def _resolve_idx(idx: int, it: CinemaItem) -> tuple[int, CinemaItem | None]:
        _check_stop(stop)
        routes = match_playable_routes(resolvers, it.title, year=it.year, proxy=proxy, timeout=3.2, fast_mode=True, stop=stop)
        if not routes and len(resolvers) > 4:
            routes = match_playable_routes(resolvers[4:8], it.title, year=it.year, proxy=proxy, timeout=3.2, fast_mode=True, stop=stop)
        if not routes:
            return idx, None
        ep_cnt = len(routes[0].episodes)
        qtag = f"{routes[0].quality} · " if routes[0].quality else ""
        ep_tag = f"{qtag}{len(routes)} 线" if ep_cnt <= 1 else f"{qtag}{ep_cnt} 集 / {len(routes)} 线"
        return idx, replace(it, routes=routes, remarks=ep_tag)

    done_n = 0
    pool = ThreadPoolExecutor(max_workers=min(6, max(1, total_n)))
    try:
        futs = [pool.submit(_resolve_idx, i, it) for i, it in enumerate(batch)]
        try:
            for fut in as_completed(futs, timeout=max(0.2, min(_timeout_scalar(timeout, 8.0), 6.0))):
                done_n += 1
                try:
                    idx, res_it = fut.result()
                    if res_it is not None:
                        resolved_map[idx] = res_it
                    if callable(on_item_resolved):
                        on_item_resolved(res_it, done_n, total_n)
                except Exception:
                    if callable(on_item_resolved):
                        on_item_resolved(None, done_n, total_n)
        except TimeoutError:
            pass
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    _save_disk_resolve_cache()
    ordered_playable = [resolved_map[i] for i in sorted(resolved_map)]
    filtered = max(0, total_n - len(ordered_playable))
    return ordered_playable, cats, filtered


def search_cinema_sources(
    sources: Iterable[CinemaSource],
    keyword: str,
    *,
    selected_site: CinemaSource | None = None,
    proxy: str | None = None,
    timeout: float = 6.0,
    on_batch=None,
    on_partial=None,
    wave1_budget: float = _WAVE1_PARTIAL_BUDGET_S,
    stop=None,
) -> tuple[list[CinemaItem], dict[str, str], int]:
    """Two-wave sub-0.9s streaming search across Top-6 ``<1.0s`` Wave-1 fast resolvers + Wave-2 background resolvers.

    Wave-1 dispatches the Top-6 lowest-EWMA ``< 1.0s`` healthy VOD nodes onto priority worker slots first,
    emitting playable cards via ``on_partial`` (and ``on_batch``) immediately as the fastest responders return
    (typically ``< 0.3s - 0.85s``) without waiting for slow Wave-2 stragglers. Wave-2 runs concurrently in the
    background, merging multi-source routes by normalized ``title + year`` and keeping the lowest-latency
    route at ``item.routes[0]`` (default preferred playback route).
    """
    all_srcs = list(sources)
    resolvers = resolver_sources_from(all_srcs, for_search=True)
    kw = str(keyword or "").strip()
    if not kw:
        return [], {}, 0

    wave1_resolvers, wave2_resolvers = partition_search_waves(
        resolvers,
        wave1_size=_WAVE1_FAST_COUNT,
        fast_threshold_ms=_WAVE1_FAST_LATENCY_MS,
    )
    wave1_ids = {s.id for s in wave1_resolvers}

    # Priority submission order: Wave-1 fast VODs ALWAYS claim the first worker threads,
    # followed by Wave-2 VODs and any catalog-only selected_site.
    targets: list[CinemaSource] = list(wave1_resolvers)
    seen_target_ids: set[str] = {s.id for s in targets}
    for r in wave2_resolvers:
        if r.id not in seen_target_ids:
            seen_target_ids.add(r.id)
            targets.append(r)
    if (
        selected_site is not None
        and selected_site.enabled
        and selected_site.kind != "hot_aggregator"
        and selected_site.id not in seen_target_ids
    ):
        seen_target_ids.add(selected_site.id)
        targets.append(selected_site)
    if not targets:
        return [], {}, 0

    vod_items: list[CinemaItem] = []
    catalog_only_items: list[CinemaItem] = []
    statuses: dict[str, str] = {}

    t_search_start = time.monotonic()
    wall_budget = max(0.05, min(_timeout_scalar(timeout, 6.0), _CINEMA_SEARCH_WALL_BUDGET_S))
    search_deadline = t_search_start + wall_budget
    _w1_cap = max(0.05, min(float(wave1_budget or _WAVE1_PARTIAL_BUDGET_S), wall_budget))
    per_src_timeout = _http_timeout_pair(
        wall_budget,
        connect_cap=_CINEMA_SEARCH_CONNECT_TIMEOUT_S,
        read_cap=_CINEMA_SEARCH_READ_TIMEOUT_S,
    )

    def _run(src: CinemaSource) -> tuple[CinemaSource, list[CinemaItem], str]:
        t0 = time.monotonic()
        try:
            items, _cats = fetch_cinema_catalog(src, keyword=kw, page=1, proxy=proxy, timeout=per_src_timeout, stop=stop)
            ms = max(1, int((time.monotonic() - t0) * 1000))
            known_lat = get_source_latency_ms(src.id) or ms
            stamped_items = [
                replace(
                    it,
                    routes=tuple(rt if rt.latency_ms > 0 else replace(rt, latency_ms=known_lat) for rt in it.routes),
                )
                if it.routes
                else it
                for it in items
            ]
            return src, stamped_items, f"命中 {len(stamped_items)} 条 ({ms}ms)"
        except Exception as exc:
            return src, [], f"失败：{str(exc)[:50]}"

    def _sort_playable(items_in: list[CinemaItem]) -> list[CinemaItem]:
        out = [it for it in merge_and_rank_cinema_items(items_in) if it.playable]
        out.sort(
            key=lambda it: (
                title_match_score(kw, it.title),
                -(it.routes[0].latency_ms if it.routes and it.routes[0].latency_ms > 0 else 950),
                len(it.routes),
                1 if it.poster_url else 0,
            ),
            reverse=True,
        )
        return out

    def _emit_streaming_progress(snap: list[CinemaItem], dn: int, tn: int) -> None:
        if callable(on_partial):
            try:
                _invoke_partial_callback(on_partial, snap, dn, tn, statuses)
            except Exception:
                pass
        if callable(on_batch):
            try:
                on_batch(snap, dn, tn)
            except Exception:
                pass

    done_n = 0
    wave1_done_n = 0
    partial_emitted = False
    total_t = len(targets)
    pool = ThreadPoolExecutor(max_workers=min(_CINEMA_SEARCH_MAX_WORKERS, total_t))
    try:
        # Submit Wave-1 fast resolvers first so they never queue behind slow Wave-2 hosts
        fut_map = {pool.submit(_run, s): s for s in targets}
        try:
            for fut in as_completed(fut_map, timeout=max(0.05, search_deadline - time.monotonic())):
                done_n += 1
                src_fallback = fut_map[fut]
                try:
                    src, items, st = fut.result()
                except Exception as exc:
                    src, items, st = src_fallback, [], f"失败：{str(exc)[:50]}"
                statuses[src.id] = st
                if src.id in wave1_ids:
                    wave1_done_n += 1
                added_playable = False
                for it in items:
                    if it.playable:
                        vod_items.append(it)
                        added_playable = True
                    else:
                        catalog_only_items.append(it)
                wave1_complete = bool(wave1_ids) and wave1_done_n == len(wave1_ids)
                wave1_window_hit = (time.monotonic() - t_search_start) >= _w1_cap and bool(vod_items) and not partial_emitted
                if (callable(on_partial) or callable(on_batch)) and (
                    added_playable or done_n == total_t or (wave1_complete and bool(vod_items) and not partial_emitted) or wave1_window_hit
                ):
                    snap_now = _sort_playable(vod_items)
                    if snap_now or done_n == total_t:
                        partial_emitted = partial_emitted or bool(snap_now)
                        _emit_streaming_progress(snap_now, done_n, total_t)
        except TimeoutError:
            for fut, src in fut_map.items():
                if src.id in statuses:
                    continue
                if fut.done():
                    try:
                        s_done, items_done, st_done = fut.result(timeout=0)
                        statuses[s_done.id] = st_done
                        for it in items_done:
                            if it.playable:
                                vod_items.append(it)
                            else:
                                catalog_only_items.append(it)
                        continue
                    except Exception:
                        pass
                statuses[src.id] = "超时已跳过"
            if callable(on_partial) or callable(on_batch):
                _emit_streaming_progress(_sort_playable(vod_items), total_t, total_t)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    merged = merge_and_rank_cinema_items(vod_items)
    filtered_out = 0
    unmatched_cat: list[CinemaItem] = []
    # First: enrich already-matched vod_items in-place (prevents duplicate search cards!)
    for cat_it in catalog_only_items:
        best_idx = -1
        best_sc = 0
        for idx, v_it in enumerate(merged):
            sc = title_match_score(cat_it.title, v_it.title, target_year=cat_it.year, cand_year=v_it.year)
            if sc >= 60 and sc > best_sc:
                best_sc = sc
                best_idx = idx
        if best_idx >= 0:
            v_it = merged[best_idx]
            merged[best_idx] = replace(
                v_it,
                poster_url=v_it.poster_url or cat_it.poster_url,
                detail_url=cat_it.detail_url or v_it.detail_url,
                summary=v_it.summary if len(v_it.summary) >= len(cat_it.summary) else cat_it.summary,
                download_links=tuple(dict.fromkeys((*v_it.download_links, *cat_it.download_links))),
            )
        else:
            unmatched_cat.append(cat_it)

    # Second: resolve up to 4 unmatched catalog items ONLY within remaining wall budget
    rem_budget = search_deadline - time.monotonic()
    can_probe_secondary = bool(unmatched_cat and resolvers) and (
        (not merged and rem_budget > 0.15) or (merged and rem_budget > 0.45)
    )
    if can_probe_secondary:
        to_probe = unmatched_cat[:4]
        filtered_out += max(0, len(unmatched_cat) - len(to_probe))
        probe_budget = max(0.15, rem_budget)
        pool2 = ThreadPoolExecutor(max_workers=min(4, len(to_probe)))
        try:
            fut_map2 = {
                pool2.submit(
                    match_playable_routes,
                    resolvers,
                    ci.title,
                    year=ci.year,
                    proxy=proxy,
                    timeout=probe_budget,
                    fast_mode=True,
                    stop=stop,
                ): ci
                for ci in to_probe
            }
            done2, _pending2 = wait(list(fut_map2), timeout=probe_budget)
            for fut, ci in fut_map2.items():
                if fut not in done2:
                    filtered_out += 1
                    continue
                try:
                    mr = fut.result()
                except Exception:
                    mr = ()
                if mr:
                    merged.append(replace(ci, routes=mr, remarks=f"可播 · {len(mr)} 线"))
                else:
                    filtered_out += 1
        finally:
            pool2.shutdown(wait=False, cancel_futures=True)
    else:
        filtered_out += len(unmatched_cat)

    final = _sort_playable(merged)
    return final, statuses, filtered_out


def probe_cinema_source(
    source: CinemaSource,
    *,
    proxy: str | None = None,
    timeout: float = 8.0,
    deep_play_check: bool = True,
) -> tuple[bool, int, str]:
    """Run a live latency & deep playable-stream health check against one cinema source."""
    t0 = time.monotonic()
    try:
        items, cats = fetch_cinema_catalog(source, page=1, proxy=proxy, timeout=timeout)
        api_ms = int((time.monotonic() - t0) * 1000)
        if deep_play_check and source.kind in _RESOLVER_VOD_KINDS:
            sample_ep = next((it.routes[0].episodes[0] for it in items if it.playable and it.routes[0].episodes), None)
            if sample_ep is not None:
                hdrs = dict(source.headers) if source.headers else None
                ok_stream = verify_stream_url(sample_ep.url, headers=hdrs, proxy=proxy, timeout=min(_timeout_scalar(timeout, 4.5), 4.5))
                if not ok_stream:
                    record_source_health(source.id, ok=False, latency_ms=api_ms + 2000)
                    return False, api_ms, f"接口通但实播不可用 ({api_ms}ms)"
                record_source_health(source.id, ok=True, latency_ms=api_ms)
                return True, api_ms, f"可用 · 实播通过 · {len(items)} 条 ({api_ms}ms)"
        record_source_health(source.id, ok=True, latency_ms=api_ms)
        return True, api_ms, f"可用 · 返回 {len(items)} 条 / {len(cats)} 分类 ({api_ms}ms)"
    except Exception as exc:
        ms = int((time.monotonic() - t0) * 1000)
        record_source_health(source.id, ok=False, latency_ms=ms)
        return False, ms, f"不可用：{str(exc)[:80]}"


def collect_cinema_diagnostics(sources: Iterable[CinemaSource], base_dir, proxy_stats: dict | None = None) -> dict[str, object]:
    """Collect local Cinema runtime health, cache disk usage, and top ranked resolver latencies."""
    from pathlib import Path

    bd = Path(base_dir)
    poster_dir = bd / "cinema_posters"
    poster_bytes = 0
    poster_files = 0
    if poster_dir.is_dir():
        for p in poster_dir.iterdir():
            if p.is_file():
                try:
                    poster_bytes += p.stat().st_size
                    poster_files += 1
                except OSError:
                    pass
    resolve_file = bd / "cinema_resolve_cache.json"
    resolve_bytes = resolve_file.stat().st_size if resolve_file.is_file() else 0
    db_file = bd / "cinema_state.db"
    db_bytes = db_file.stat().st_size if db_file.is_file() else 0

    src_list = list(sources)
    enabled_vods = [s for s in rank_sources_by_health(src_list) if s.enabled and s.kind in _MACCMS_VOD_KINDS]
    top_nodes = [
        {"id": s.id, "name": s.name, "latency_ms": get_source_latency_ms(s.id)}
        for s in enabled_vods[:6]
    ]
    return {
        "enabled_sources": sum(1 for s in src_list if s.enabled),
        "total_sources": len(src_list),
        "poster_files": poster_files,
        "poster_mb": round(poster_bytes / (1024 * 1024), 2),
        "resolve_kb": round(resolve_bytes / 1024, 1),
        "db_kb": round(db_bytes / 1024, 1),
        "top_nodes": top_nodes,
        "proxy_stats": dict(proxy_stats or {}),
    }


def clear_cinema_caches(base_dir) -> tuple[int, float]:
    """Clear poster disk cache & title-resolve cache; returns (removed_files, freed_mb)."""
    from pathlib import Path

    bd = Path(base_dir)
    removed = 0
    freed = 0
    poster_dir = bd / "cinema_posters"
    if poster_dir.is_dir():
        for p in list(poster_dir.iterdir()):
            if p.is_file():
                try:
                    freed += p.stat().st_size
                    p.unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    pass
    for fname in ("cinema_resolve_cache.json", "cinema_health.json"):
        fp = bd / fname
        if fp.is_file():
            try:
                freed += fp.stat().st_size
                fp.unlink(missing_ok=True)
                removed += 1
            except OSError:
                pass
    with _RESOLVE_CACHE_LOCK:
        _RESOLVE_CACHE.clear()
    reset_source_health()
    return removed, round(freed / (1024 * 1024), 2)
