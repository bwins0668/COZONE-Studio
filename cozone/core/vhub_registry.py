"""Source registry, mirror health tracking, cover loader, and persistence for 聚合视频 (vhub).

User toggles and custom sources persist in ``<app_dir>/vhub_sources.json``.
``active_sources()`` strictly returns ONLY active playable sources (zero dead
"停用" chips on the primary source strip), while ``all_manageable_sources()``
exposes built-in, custom, and archived-legacy entries for the 「源管理」 drawer.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError, as_completed
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
from typing import Any
import unicodedata
from urllib.parse import urlsplit

from . import durable as _durable
from .settings import app_dir
from .vhub_models import (
    DEFAULT_DESKTOP_UA,
    DEFAULT_HTTP_TIMEOUT,
    VHUB_HTTP_POOL_CONNECTIONS,
    VHUB_HTTP_POOL_MAXSIZE,
    VhubSiteAdapter,
    VhubVideoItem,
    _ensure_maccms_adapter_xml_compatible,
    detect_challenge_kind,
    ensure_vhub_session_pool,
    extract_av_code,
    get_vhub_http_session,
    is_compliant_vhub_text,
    is_maccms_endpoint,
    validate_vhub_url,
    vhub_http_get,
)
from .vhub_modules import ARCHIVED_LEGACY_MODULES
from .vhub_sites import (
    GenericWebSiteAdapter,
    MacCmsVodAdapter,
    create_builtin_adapters as _base_create_builtin_adapters,
)

_ensure_maccms_adapter_xml_compatible()

logger = logging.getLogger(__name__)

SOURCES_FILENAME = "vhub_sources.json"
SOURCES_SCHEMA = 1
MAX_COVER_BYTES = 4 * 1024 * 1024
COVER_TIMEOUT_S: tuple[float, float] = DEFAULT_HTTP_TIMEOUT
REGISTRY_HTTP_POOL_CONNECTIONS: int = VHUB_HTTP_POOL_CONNECTIONS
REGISTRY_HTTP_POOL_MAXSIZE: int = VHUB_HTTP_POOL_MAXSIZE


def get_vhub_registry_session() -> Any:
    """Return the thread-local pooled ``requests.Session`` for registry probes and covers.

    Ensures ``HTTPAdapter(pool_connections=96, pool_maxsize=96)`` is mounted on both
    ``http://`` and ``https://`` to avoid TLS pool thrashing across concurrent sources.
    """
    return ensure_vhub_session_pool(
        get_vhub_http_session(),
        pool_connections=REGISTRY_HTTP_POOL_CONNECTIONS,
        pool_maxsize=REGISTRY_HTTP_POOL_MAXSIZE,
    )

_KEY_SLUG_RE = re.compile(r"[^a-z0-9_-]+")
_MACCMS_URL_HINT_RE = re.compile(
    r"(?:/provide/vod|/api\.php|/api/json\.php|/apijson\.php|/at/(?:json|xml)|[?&]ac=(?:list|detail|videolist))",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class VhubSourceEntry:
    key: str
    title: str
    kind: str  # "builtin_web" | "builtin_maccms" | "custom_maccms" | "custom_web" | "archived_legacy"
    enabled: bool
    entry_url: str
    requires_webengine: bool
    reason: str = ""
    latency_ms: int | None = None


class SiteHealthTracker:
    """Thread-safe session-level mirror failover and latency tracker."""

    COOLDOWN_S = 180.0

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # key -> base_url -> {"latency_ms": int, "fails": int, "cooldown_until": float, "ok": int}
        self._mirrors: dict[str, dict[str, dict[str, Any]]] = {}
        self._site_latency: dict[str, int] = {}
        self._site_ok_count: dict[str, int] = {}

    def record_success(self, key: str, base_url: str, latency_ms: int | float) -> None:
        k = str(key or "").strip()
        b = str(base_url or "").strip().rstrip("/")
        ms = max(1, int(round(latency_ms)))
        if not k:
            return
        with self._lock:
            self._site_latency[k] = ms
            self._site_ok_count[k] = int(self._site_ok_count.get(k) or 0) + 1
            if b:
                slot = self._mirrors.setdefault(k, {}).setdefault(
                    b, {"latency_ms": ms, "fails": 0, "cooldown_until": 0.0, "ok": 0}
                )
                prev = int(slot.get("latency_ms") or ms)
                slot["latency_ms"] = ms if slot["ok"] == 0 else int(prev * 0.6 + ms * 0.4)
                slot["fails"] = 0
                slot["cooldown_until"] = 0.0
                slot["ok"] = int(slot.get("ok") or 0) + 1
                slot.pop("last_error", None)

    def record_failure(self, key: str, base_url: str, reason: str = "") -> None:
        k = str(key or "").strip()
        b = str(base_url or "").strip().rstrip("/")
        if not k or not b:
            return
        now = time.monotonic()
        with self._lock:
            slot = self._mirrors.setdefault(k, {}).setdefault(
                b, {"latency_ms": 9999, "fails": 0, "cooldown_until": 0.0, "ok": 0}
            )
            slot["fails"] = int(slot.get("fails") or 0) + 1
            if reason:
                slot["last_error"] = str(reason)[:120]
            if slot["fails"] >= 2:
                slot["cooldown_until"] = now + self.COOLDOWN_S

    def failure_count(self, key: str, base_url: str) -> int:
        k = str(key or "").strip()
        b = str(base_url or "").strip().rstrip("/")
        if not k or not b:
            return 0
        with self._lock:
            info = self._mirrors.get(k, {}).get(b)
            return int(info.get("fails") or 0) if info else 0

    def is_in_cooldown(self, key: str, base_url: str) -> bool:
        k = str(key or "").strip()
        b = str(base_url or "").strip().rstrip("/")
        if not k or not b:
            return False
        now = time.monotonic()
        with self._lock:
            info = self._mirrors.get(k, {}).get(b)
            return bool(info and float(info.get("cooldown_until") or 0.0) > now)

    def success_count(self, key: str) -> int:
        with self._lock:
            return int(self._site_ok_count.get(str(key or "").strip()) or 0)

    def ordered_mirrors(self, key: str, mirrors: Sequence[str]) -> list[str]:
        cleaned = [str(m).strip().rstrip("/") for m in mirrors if str(m or "").strip()]
        if len(cleaned) <= 1:
            return cleaned
        now = time.monotonic()
        with self._lock:
            site_map = dict(self._mirrors.get(str(key or "").strip(), {}))

        def _rank(idx_url: tuple[int, str]) -> tuple[int, int, int, int]:
            idx, u = idx_url
            info = site_map.get(u)
            if not info:
                return (0, 0, 5000, idx)
            in_cooldown = 1 if float(info.get("cooldown_until") or 0.0) > now else 0
            fails = int(info.get("fails") or 0)
            lat = int(info.get("latency_ms") or 5000)
            return (in_cooldown, fails, lat, idx)

        return [u for _, u in sorted(enumerate(cleaned), key=_rank)]

    def best_mirror(self, key: str, mirrors: Sequence[str]) -> str:
        ordered = self.ordered_mirrors(key, mirrors)
        return ordered[0] if ordered else ""

    def latency_ms(self, key: str) -> int | None:
        with self._lock:
            return self._site_latency.get(str(key or "").strip())

    def reset(self, key: str = "") -> None:
        with self._lock:
            if key:
                self._mirrors.pop(key, None)
                self._site_latency.pop(key, None)
                self._site_ok_count.pop(key, None)
            else:
                self._mirrors.clear()
                self._site_latency.clear()
                self._site_ok_count.clear()


@dataclass
class _BuiltinRegistration:
    adapter: VhubSiteAdapter
    kind: str
    default_enabled: bool
    reason: str


_REGISTRY_LOCK = threading.RLock()
_HEALTH = SiteHealthTracker()
_BUILTIN_REGS: dict[str, _BuiltinRegistration] = {}
_DEFAULTS_REGISTERED = False
_DEFAULTS_FACTORY: Any = None
_CUSTOM_ADAPTER_CACHE: dict[tuple[str, str, str], VhubSiteAdapter] = {}
_STORE_CACHE_KEY: tuple[str, int, int] | None = None
_STORE_CACHE_DATA: dict[str, Any] | None = None


def health_tracker() -> SiteHealthTracker:
    return _HEALTH


def sources_path() -> Path:
    return app_dir() / SOURCES_FILENAME


def _infer_builtin_kind(adapter: VhubSiteAdapter) -> str:
    if isinstance(adapter, MacCmsVodAdapter):
        return "builtin_maccms"
    return "builtin_web"


def register_builtin_adapter(
    adapter: VhubSiteAdapter,
    *,
    default_enabled: bool = True,
    reason: str = "",
) -> None:
    """Register (or replace) a built-in site adapter in the active registry."""
    key = str(getattr(adapter, "key", "") or "").strip()
    if not key:
        raise ValueError("adapter.key 不能为空")
    kind = _infer_builtin_kind(adapter)
    default_reason = reason or (
        "MacCMS 标准免登 JSON 源（Full / Lite 通用）"
        if kind == "builtin_maccms"
        else "内置公开视频源（两级流解析 + 独立播放器）"
    )
    with _REGISTRY_LOCK:
        _BUILTIN_REGS[key] = _BuiltinRegistration(
            adapter=adapter,
            kind=kind,
            default_enabled=bool(default_enabled),
            reason=default_reason,
        )


_BUILTIN_REASONS: dict[str, str] = {
    "maccms_shayu": "MacCMS v10 公开 JSON 片库，多分类直连 HLS（Full / Lite 通用）",
    "maccms_fanhao": "MacCMS v10 双镜像公开 JSON 片库，直连 HLS（Full / Lite 通用）",
    "maccms_hsck": "MacCMS v10 多镜像公开 JSON 片库，直连 HLS（Full / Lite 通用）",
    "maccms_155zy": "MacCMS v10 公开 JSON 片库，直连 HLS（Full / Lite 通用）",
    "maccms_91md": "MacCMS v10 公开 JSON 片库，直连 HLS（Full / Lite 通用）",
    "maccms_kxgav": "MacCMS JSON 公开片库，直连 HLS（Full / Lite 通用）",
    "maccms_jkun": "MacCMS v10 公开 JSON 片库，直连 HLS（Full / Lite 通用）",
    "maccms_xingba": "MacCMS v10 双镜像公开 JSON 片库，直连 HLS（Full / Lite 通用）",
    "maccms_lebo": "MacCMS v10 公开 JSON 片库，直连 HLS（Full / Lite 通用）",
    "maccms_yutu": "MacCMS v10 公开 JSON 片库，直连 HLS（Full / Lite 通用）",
    "maccms_lajiao": "MacCMS v10 公开 JSON 片库，直连 HLS（Full / Lite 通用）",
    "maccms_didi": "MacCMS v10 公开 JSON 片库，直连 HLS（Full / Lite 通用）",
    "maccms_aosika": "MacCMS v10 公开 JSON 片库，直连 HLS（Full / Lite 通用）",
    "maccms_senlin": "MacCMS v10 双镜像 JSON 片库，直连 HLS（Full / Lite 通用）",
    "maccms_naixx": "MacCMS v10 公开 JSON 片库，多分类直连 HLS（Full / Lite 通用）",
    "maccms_souav": "MacCMS v10 公开 JSON 片库，多分类直连 HLS（Full / Lite 通用）",
    "missav": "静态镜像直连 + Dean Edwards 解包 HLS（Full / Lite 通用，CF 时自动回退验证）",
    "njavtv": "静态 HTML 目录 + Dean Edwards 解包 HLS（Full / Lite 通用）",
    "mw": "静态目录 + 嵌入页 HLS 直链（Full / Lite 通用）",
    "p91": "公开分区静态解析 MP4 直链（Full / Lite 通用）",
    "eporner": "公开 REST JSON API + 自适应 HLS / MP4（Full / Lite 通用）",
    "xvideos": "静态 HTML 目录 + 自适应 HLS / MP4 与字幕（Full / Lite 通用）",
    "xhamster": "静态 HTML 目录 + 自适应 HLS（Full / Lite 通用）",
    "porntrex": "静态 KVS 目录 + 480P–4K MP4 直链（Full / Lite 通用）",
    "javbangers": "静态 KVS 目录 + 多画质 MP4 直链（Full / Lite 通用）",
    "hqporner": "静态目录 + 多画质 MP4 直链（Full / Lite 通用）",
    "redtube": "静态 HTML 目录 + 多画质 HLS / MP4 直链（Full / Lite 通用）",
    "tnaflix": "静态 HTML 目录 + 多画质 MP4 / HLS 直链（Full / Lite 通用）",
    "youporn": "静态 HTML 目录 + 多画质 HLS / MP4 直链（Full / Lite 通用）",
    "vjav": "公开 JSON 目录 + 多画质 MP4 直链（Full / Lite 通用）",
    "txxx": "公开 JSON 目录 + 多画质 MP4 直链（Full / Lite 通用）",
    "empflix": "静态 HTML 目录 + 多画质 MP4 直链（Full / Lite 通用）",
    "jable": "Cloudflare 公开网页源（完整版静默过盾 + HLS 独立播放）",
    "avple": "Cloudflare 动态网页源（完整版静默嗅探 HLS 独立播放）",
    "maccms_dadi": "MacCMS 标准公开 XML 片库，多分类直连 HLS（Full / Lite 通用）",
    "maccms_lsb": "MacCMS v10 公开 JSON 片库，多分类直连 HLS（Full / Lite 通用）",
    "maccms_vnzy": "MacCMS v10 公开 JSON 片库，多分类直连 HLS（Full / Lite 通用）",
    "maccms_jingpin": "MacCMS v10 公开 JSON 片库，多分类直连 HLS（Full / Lite 通用）",
    "maccms_taohua": "MacCMS v10 公开 JSON 片库，多分类直连 HLS（Full / Lite 通用）",
    "maccms_dytt": "MacCMS v10 高速 JSON 片库，直连 HLS（Full / Lite 通用）",
    "maccms_subo": "MacCMS v10 高速 JSON 片库，直连 HLS（Full / Lite 通用）",
    "maccms_huya": "MacCMS v10 高速 JSON 片库，直连 HLS（Full / Lite 通用）",
    "maccms_ikun": "MacCMS v10 高速 JSON 片库，直连 HLS（Full / Lite 通用）",
    "maccms_zuida": "MacCMS v10 高速 JSON 片库，直连 HLS（Full / Lite 通用）",
    "maccms_ckzy": "MacCMS v10 高速 JSON 片库，直连 HLS（Full / Lite 通用）",
    "maccms_baiduyun": "MacCMS v10 高速 JSON 片库，直连 HLS（Full / Lite 通用）",
    "maccms_yinghua": "MacCMS v10 公开 JSON 片库，直连 HLS（Full / Lite 通用）",
    "maccms_feifan": "MacCMS v10 公开 JSON 片库，直连 HLS（Full / Lite 通用）",
    "maccms_ruyi": "MacCMS v10 公开 JSON 片库，直连 HLS（Full / Lite 通用）",
    "maccms_1080zy": "MacCMS v10 高清 JSON 片库，直连 HLS（Full / Lite 通用）",
    "maccms_liangzi": "MacCMS v10 JSON/XML 双模片库，直连 HLS（Full / Lite 通用）",
    "maccms_hongniu": "MacCMS v10 公开 JSON 片库，直连 HLS（Full / Lite 通用）",
    "maccms_jisu": "MacCMS v10 公开 JSON 片库，直连 HLS（Full / Lite 通用）",
    "maccms_haohua": "MacCMS v10 公开 JSON 片库，直连 HLS（Full / Lite 通用）",
    "maccms_360zy": "MacCMS v10 公开 JSON 片库，直连 HLS（Full / Lite 通用）",
    "maccms_modu": "MacCMS v10 公开 JSON 片库，直连 HLS（Full / Lite 通用）",
    "maccms_guangsu": "MacCMS v10 公开 JSON 片库，直连 HLS（Full / Lite 通用）",
    "maccms_baofeng": "MacCMS v10 公开 JSON 片库，直连 HLS（Full / Lite 通用）",
    "maccms_uku": "MacCMS v10 双镜像 JSON 片库，直连 HLS（Full / Lite 通用）",
    "maccms_xinlang": "MacCMS v10 公开 JSON 片库，直连 HLS（Full / Lite 通用）",
}

# Verified non-duplicate-domain MacCMS v10 JSON / XML direct HLS expansion pool (v1.1.0 S21).
_EXPANDED_MACCMS_SPECS: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    ("maccms_dadi", "大地资源", "https://dadiapi.com/api.php/provide/vod/at/xml/", ()),
    ("maccms_lsb", "LSB资源", "https://apilsbzy1.com/api.php/provide/vod/", ()),
    ("maccms_vnzy", "越南资源", "https://vnzyz.com/api.php/provide/vod/", ()),
    ("maccms_jingpin", "精品资源", "https://www.jingpinx.com/api.php/provide/vod/", ()),
    ("maccms_taohua", "桃花资源", "https://thzy1.me/api.php/provide/vod/", ()),
    ("maccms_dytt", "天堂资源", "http://caiji.dyttzyapi.com/api.php/provide/vod/", ()),
    ("maccms_subo", "速播资源", "https://subocaiji.com/api.php/provide/vod/", ()),
    ("maccms_huya", "虎牙资源", "https://www.huyaapi.com/api.php/provide/vod/", ()),
    ("maccms_ikun", "爱坤资源", "https://ikunzyapi.com/api.php/provide/vod/", ()),
    ("maccms_zuida", "最大资源", "https://api.zuidapi.com/api.php/provide/vod/", ()),
    ("maccms_ckzy", "CK资源", "https://ckzy.me/api.php/provide/vod/", ()),
    ("maccms_baiduyun", "BD资源", "https://api.apibdzy.com/api.php/provide/vod/", ()),
    ("maccms_yinghua", "樱花资源", "https://m3u8.apiyhzy.com/api.php/provide/vod/", ()),
    ("maccms_feifan", "非凡资源", "https://cj.ffzyapi.com/api.php/provide/vod/", ()),
    ("maccms_ruyi", "如意资源", "https://cj.rycjapi.com/api.php/provide/vod/", ()),
    ("maccms_1080zy", "1080资源", "https://api.1080zyku.com/inc/apijson.php", ()),
    (
        "maccms_liangzi",
        "量子资源",
        "https://cj.lziapi.com/api.php/provide/vod/",
        ("https://cj.lziapi.com/api.php/provide/vod/at/xml/",),
    ),
    ("maccms_hongniu", "红牛资源", "https://www.hongniuzy2.com/api.php/provide/vod/", ()),
    ("maccms_jisu", "吉速资源", "https://jszyapi.com/api.php/provide/vod/", ()),
    ("maccms_haohua", "豪华资源", "https://hhzyapi.com/api.php/provide/vod/", ()),
    ("maccms_360zy", "360资源", "https://360zy.com/api.php/provide/vod/", ()),
    ("maccms_modu", "魔都资源", "https://www.mdzyapi.com/api.php/provide/vod/", ()),
    ("maccms_guangsu", "光速资源", "https://api.guangsuapi.com/api.php/provide/vod/", ()),
    ("maccms_baofeng", "暴风资源", "https://bfzyapi.com/api.php/provide/vod/", ()),
    (
        "maccms_uku",
        "U酷资源",
        "https://api.ukuapi88.com/api.php/provide/vod/",
        ("https://api.ukuapi.com/api.php/provide/vod/",),
    ),
    ("maccms_xinlang", "新浪资源", "https://api.xinlangapi.com/xinlangapi.php/provide/vod/", ()),
)

# Measured probe latency priors (ms) used only before live session probes complete;
# code-indexed fast MacCMS repositories rank in the default Top-8 for instant code lookup.
_MACCMS_BASELINE_LATENCY_MS: dict[str, int] = {
    "maccms_fanhao": 281,
    "maccms_91md": 389,
    "maccms_dadi": 562,
    "maccms_lsb": 828,
    "maccms_senlin": 843,
    "maccms_naixx": 953,
    "maccms_shayu": 960,
    "maccms_155zy": 980,
    "maccms_hsck": 1020,
    "maccms_souav": 1050,
    "maccms_jkun": 1080,
    "maccms_yutu": 1120,
    "maccms_xingba": 1150,
    "maccms_lebo": 1180,
    "maccms_lajiao": 1220,
    "maccms_didi": 1260,
    "maccms_aosika": 1300,
    "maccms_vnzy": 1414,
    "maccms_jingpin": 1687,
    "maccms_taohua": 1750,
    "maccms_kxgav": 1820,
}


def _create_expanded_maccms_adapters() -> list[VhubSiteAdapter]:
    _ensure_maccms_adapter_xml_compatible()
    return [
        MacCmsVodAdapter(key=key, title=title, api_url=api_url, mirrors=mirrors)
        for key, title, api_url, mirrors in _EXPANDED_MACCMS_SPECS
    ]


def create_builtin_adapters() -> list[VhubSiteAdapter]:
    """Instantiate all 60 active built-in site adapters (34 core + 26 verified MacCMS JSON/XML)."""
    _ensure_maccms_adapter_xml_compatible()
    adapters = list(_base_create_builtin_adapters())
    seen = {str(getattr(a, "key", "") or "").strip() for a in adapters}
    for adapter in _create_expanded_maccms_adapters():
        if adapter.key not in seen:
            seen.add(adapter.key)
            adapters.append(adapter)
    return adapters


def _ensure_defaults_registered() -> None:
    global _DEFAULTS_REGISTERED, _DEFAULTS_FACTORY
    if _DEFAULTS_REGISTERED and _BUILTIN_REGS and _DEFAULTS_FACTORY is create_builtin_adapters:
        return
    with _REGISTRY_LOCK:
        if _DEFAULTS_REGISTERED and _BUILTIN_REGS and _DEFAULTS_FACTORY is create_builtin_adapters:
            return
        factory = create_builtin_adapters
        for adapter in factory():
            if adapter.key not in _BUILTIN_REGS:
                register_builtin_adapter(
                    adapter,
                    default_enabled=True,
                    reason=_BUILTIN_REASONS.get(adapter.key, ""),
                )
        _DEFAULTS_REGISTERED = True
        _DEFAULTS_FACTORY = factory


def _clone_store(store: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema": int(store.get("schema") or SOURCES_SCHEMA),
        "toggles": dict(store.get("toggles") or {}),
        "custom_sources": [dict(r) if isinstance(r, dict) else r for r in (store.get("custom_sources") or ())],
    }


def _invalidate_store_cache() -> None:
    global _STORE_CACHE_KEY, _STORE_CACHE_DATA
    with _REGISTRY_LOCK:
        _STORE_CACHE_KEY = None
        _STORE_CACHE_DATA = None


def _read_store() -> dict[str, Any]:
    global _STORE_CACHE_KEY, _STORE_CACHE_DATA
    path = sources_path()
    try:
        st = path.stat()
    except FileNotFoundError:
        _invalidate_store_cache()
        return {"schema": SOURCES_SCHEMA, "toggles": {}, "custom_sources": []}
    except OSError:
        logger.exception("vhub_registry: unreadable sources file ignored: %s", path)
        return {"schema": SOURCES_SCHEMA, "toggles": {}, "custom_sources": []}

    cache_key = (str(path), int(st.st_mtime_ns), int(st.st_size))
    with _REGISTRY_LOCK:
        if _STORE_CACHE_KEY == cache_key and _STORE_CACHE_DATA is not None:
            return _clone_store(_STORE_CACHE_DATA)

    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw) if raw.strip() else {}
    except FileNotFoundError:
        _invalidate_store_cache()
        return {"schema": SOURCES_SCHEMA, "toggles": {}, "custom_sources": []}
    except Exception:  # noqa: BLE001 - corrupted file degrades cleanly
        logger.exception("vhub_registry: unreadable sources file ignored: %s", path)
        return {"schema": SOURCES_SCHEMA, "toggles": {}, "custom_sources": []}

    if not isinstance(data, dict):
        return {"schema": SOURCES_SCHEMA, "toggles": {}, "custom_sources": []}

    toggles = data.get("toggles")
    customs = data.get("custom_sources")
    parsed = {
        "schema": int(data.get("schema") or SOURCES_SCHEMA),
        "toggles": dict(toggles) if isinstance(toggles, dict) else {},
        "custom_sources": list(customs) if isinstance(customs, list) else [],
    }
    with _REGISTRY_LOCK:
        _STORE_CACHE_KEY = cache_key
        _STORE_CACHE_DATA = _clone_store(parsed)
    return parsed


def _write_store(store: dict[str, Any]) -> None:
    path = sources_path()
    payload = {
        "schema": SOURCES_SCHEMA,
        "toggles": dict(store.get("toggles") or {}),
        "custom_sources": list(store.get("custom_sources") or []),
    }
    _durable.atomic_write_text(
        path,
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
        retries=_durable.BACKGROUND_RETRIES,
        max_wait=_durable.BACKGROUND_MAX_WAIT,
    )
    _invalidate_store_cache()


def _detect_custom_kind(url: str, requested_kind: str) -> str:
    req = str(requested_kind or "auto").strip().lower()
    if req in ("custom_maccms", "maccms", "maccms_json", "maccms_xml", "json", "xml", "vod"):
        return "custom_maccms"
    if req in ("custom_web", "web", "html"):
        return "custom_web"
    return "custom_maccms" if _MACCMS_URL_HINT_RE.search(url) else "custom_web"


def _make_custom_adapter(record: dict[str, Any], *, allow_loopback: bool = False) -> VhubSiteAdapter | None:
    key = str(record.get("key") or "").strip()
    title = str(record.get("title") or key).strip()
    url = str(record.get("url") or "").strip()
    kind = _detect_custom_kind(url, str(record.get("kind") or "auto"))
    allow_lb = bool(allow_loopback or record.get("allow_loopback_for_tests"))
    if not key or not url:
        return None
    try:
        safe_url = validate_vhub_url(url, allow_loopback_for_tests=allow_lb)
    except ValueError:
        return None

    cache_key = (key, kind, safe_url)
    with _REGISTRY_LOCK:
        cached = _CUSTOM_ADAPTER_CACHE.get(cache_key)
        if cached is not None:
            cached.title = title
            return cached
        adapter: VhubSiteAdapter
        if kind == "custom_maccms":
            adapter = MacCmsVodAdapter(
                key=key,
                title=title,
                api_url=safe_url,
                allow_loopback_for_tests=allow_lb,
            )
        else:
            adapter = GenericWebSiteAdapter(
                key=key,
                title=title,
                entry_url=safe_url,
                allow_loopback_for_tests=allow_lb,
            )
        _CUSTOM_ADAPTER_CACHE[cache_key] = adapter
        return adapter


def _valid_custom_records(store: dict[str, Any]) -> list[dict[str, Any]]:
    valid: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in store.get("custom_sources") or ():
        if not isinstance(row, dict):
            continue
        key = str(row.get("key") or "").strip()
        url = str(row.get("url") or "").strip()
        if not key or not url or key in seen:
            continue
        allow_lb = bool(row.get("allow_loopback_for_tests"))
        try:
            safe_url = validate_vhub_url(url, allow_loopback_for_tests=allow_lb)
        except ValueError:
            continue
        seen.add(key)
        valid.append(
            {
                "key": key,
                "title": str(row.get("title") or key).strip(),
                "url": safe_url,
                "kind": _detect_custom_kind(safe_url, str(row.get("kind") or "auto")),
                "enabled": bool(row.get("enabled", True)),
                "allow_loopback_for_tests": allow_lb,
            }
        )
    return valid


def _adapter_requires_webengine(adapter: VhubSiteAdapter) -> bool:
    return bool(getattr(adapter, "requires_webengine_catalog", False) or getattr(adapter, "requires_webengine_stream", False))


def reset_registry() -> None:
    """Clear built-in registration guard, custom adapter cache, store cache, and health metrics."""
    global _DEFAULTS_REGISTERED, _DEFAULTS_FACTORY
    with _REGISTRY_LOCK:
        _DEFAULTS_REGISTERED = False
        _DEFAULTS_FACTORY = None
        _BUILTIN_REGS.clear()
        _CUSTOM_ADAPTER_CACHE.clear()
        _invalidate_store_cache()
        _HEALTH.reset()


def reload_registry() -> None:
    """Clear cached custom adapters, store cache, and health metrics and re-verify defaults."""
    global _DEFAULTS_REGISTERED, _DEFAULTS_FACTORY
    with _REGISTRY_LOCK:
        _DEFAULTS_REGISTERED = False
        _DEFAULTS_FACTORY = None
        _CUSTOM_ADAPTER_CACHE.clear()
        _invalidate_store_cache()
        _HEALTH.reset()
        _ensure_defaults_registered()


def get_adapter(key: str) -> VhubSiteAdapter | None:
    """Return the active :class:`VhubSiteAdapter` for a built-in or custom source key."""
    _ensure_defaults_registered()
    k = str(key or "").strip()
    if not k:
        return None
    with _REGISTRY_LOCK:
        reg = _BUILTIN_REGS.get(k)
        if reg is not None:
            return reg.adapter
    store = _read_store()
    for rec in _valid_custom_records(store):
        if rec["key"] == k:
            return _make_custom_adapter(rec, allow_loopback=rec["allow_loopback_for_tests"])
    return None


def active_sources(*, lite_mode: bool = False) -> list[VhubSourceEntry]:
    """Return ONLY active playable sources (zero disabled or archived-legacy entries)."""
    _ensure_defaults_registered()
    store = _read_store()
    toggles: dict[str, Any] = store.get("toggles") or {}
    out: list[VhubSourceEntry] = []
    seen_keys: set[str] = set()

    with _REGISTRY_LOCK:
        builtin_items = list(_BUILTIN_REGS.items())

    for key, reg in builtin_items:
        enabled = bool(toggles[key]) if key in toggles else reg.default_enabled
        if not enabled:
            continue
        req_we = _adapter_requires_webengine(reg.adapter)
        if lite_mode and req_we:
            continue
        seen_keys.add(key)
        out.append(
            VhubSourceEntry(
                key=key,
                title=reg.adapter.title or key,
                kind=reg.kind,
                enabled=True,
                entry_url=_HEALTH.best_mirror(key, reg.adapter.mirrors) or reg.adapter.active_base,
                requires_webengine=req_we,
                reason=reg.reason,
                latency_ms=_HEALTH.latency_ms(key),
            )
        )

    for rec in _valid_custom_records(store):
        key = rec["key"]
        if key in seen_keys:
            continue
        enabled = bool(toggles[key]) if key in toggles else bool(rec.get("enabled", True))
        if not enabled:
            continue
        adapter = _make_custom_adapter(rec, allow_loopback=rec["allow_loopback_for_tests"])
        if adapter is None:
            continue
        req_we = _adapter_requires_webengine(adapter)
        if lite_mode and req_we:
            continue
        seen_keys.add(key)
        reason = "自定义 MacCMS VOD JSON 源" if rec["kind"] == "custom_maccms" else "自定义公开网页源"
        out.append(
            VhubSourceEntry(
                key=key,
                title=rec["title"],
                kind=rec["kind"],
                enabled=True,
                entry_url=rec["url"],
                requires_webengine=req_we,
                reason=reason,
                latency_ms=_HEALTH.latency_ms(key),
            )
        )
    return out


def top_fast_maccms_sources(
    limit: int = 8,
    *,
    sources: Sequence[VhubSourceEntry] | None = None,
) -> list[VhubSourceEntry]:
    """Return Top-N enabled ``builtin_maccms`` sources ordered by live health & latency."""
    cap = max(1, int(limit or 8))
    pool = list(sources) if sources is not None else active_sources(lite_mode=True)
    maccms_rows: list[tuple[int, VhubSourceEntry]] = []
    custom_rows: list[tuple[int, VhubSourceEntry]] = []
    for idx, entry in enumerate(pool):
        if not getattr(entry, "enabled", True):
            continue
        kind = str(getattr(entry, "kind", "") or "").strip().lower()
        if kind == "builtin_maccms":
            maccms_rows.append((idx, entry))
        elif kind == "custom_maccms":
            custom_rows.append((idx, entry))

    candidates = maccms_rows if len(maccms_rows) >= cap else (maccms_rows + custom_rows)
    if not candidates:
        return []

    def _rank(row: tuple[int, VhubSourceEntry]) -> tuple[int, int, int, int, int]:
        idx, entry = row
        is_custom = 0 if entry.kind == "builtin_maccms" else 1
        adapter = get_adapter(entry.key)
        mirrors = tuple(getattr(adapter, "mirrors", ()) or ()) if adapter is not None else ()
        best_m = (_HEALTH.best_mirror(entry.key, mirrors) if mirrors else "") or entry.entry_url
        in_cooldown = 1 if (best_m and _HEALTH.is_in_cooldown(entry.key, best_m)) else 0
        measured = _HEALTH.latency_ms(entry.key)
        if measured is None and entry.latency_ms is not None and entry.latency_ms > 0:
            measured = int(entry.latency_ms)
        if measured is not None and measured > 0:
            return (is_custom, in_cooldown, 0, int(measured), idx)
        prior = _MACCMS_BASELINE_LATENCY_MS.get(entry.key, 1500 + idx)
        return (is_custom, in_cooldown, 1, int(prior), idx)

    ordered = [entry for _, entry in sorted(candidates, key=_rank)]
    return ordered[:cap]


def fastest_maccms_source(
    *,
    sources: Sequence[VhubSourceEntry] | None = None,
) -> VhubSourceEntry | None:
    """Return the lowest-latency enabled ``builtin_maccms`` (or ``custom_maccms``) entry."""
    top = top_fast_maccms_sources(limit=1, sources=sources)
    return top[0] if top else None


def all_manageable_sources() -> list[VhubSourceEntry]:
    """Return built-in, custom, and archived-legacy entries for the 「源管理」 UI."""
    _ensure_defaults_registered()
    store = _read_store()
    toggles: dict[str, Any] = store.get("toggles") or {}
    out: list[VhubSourceEntry] = []
    seen_keys: set[str] = set()

    with _REGISTRY_LOCK:
        builtin_items = list(_BUILTIN_REGS.items())

    for key, reg in builtin_items:
        enabled = bool(toggles[key]) if key in toggles else reg.default_enabled
        req_we = _adapter_requires_webengine(reg.adapter)
        seen_keys.add(key)
        out.append(
            VhubSourceEntry(
                key=key,
                title=reg.adapter.title or key,
                kind=reg.kind,
                enabled=enabled,
                entry_url=_HEALTH.best_mirror(key, reg.adapter.mirrors) or reg.adapter.active_base,
                requires_webengine=req_we,
                reason=reg.reason,
                latency_ms=_HEALTH.latency_ms(key),
            )
        )

    for rec in _valid_custom_records(store):
        key = rec["key"]
        if key in seen_keys:
            continue
        enabled = bool(toggles[key]) if key in toggles else bool(rec.get("enabled", True))
        adapter = _make_custom_adapter(rec, allow_loopback=rec["allow_loopback_for_tests"])
        if adapter is None:
            continue
        req_we = _adapter_requires_webengine(adapter)
        seen_keys.add(key)
        reason = "自定义 MacCMS VOD JSON 源" if rec["kind"] == "custom_maccms" else "自定义公开网页源"
        out.append(
            VhubSourceEntry(
                key=key,
                title=rec["title"],
                kind=rec["kind"],
                enabled=enabled,
                entry_url=rec["url"],
                requires_webengine=req_we,
                reason=reason,
                latency_ms=_HEALTH.latency_ms(key),
            )
        )

    for legacy in ARCHIVED_LEGACY_MODULES:
        if legacy.key in seen_keys:
            continue
        seen_keys.add(legacy.key)
        out.append(
            VhubSourceEntry(
                key=legacy.key,
                title=legacy.title,
                kind="archived_legacy",
                enabled=False,
                entry_url="",
                requires_webengine=False,
                reason=legacy.reason,
                latency_ms=None,
            )
        )
    return out


def set_source_enabled(key: str, enabled: bool) -> None:
    """Enable or disable a registered built-in or custom source and persist to disk."""
    _ensure_defaults_registered()
    k = str(key or "").strip()
    if not k:
        raise KeyError("源标识不能为空")

    with _REGISTRY_LOCK:
        is_builtin = k in _BUILTIN_REGS
        store = _read_store()
        customs = list(store.get("custom_sources") or [])
        custom_idx = next((i for i, r in enumerate(customs) if isinstance(r, dict) and r.get("key") == k), -1)
        if not is_builtin and custom_idx < 0:
            if any(m.key == k for m in ARCHIVED_LEGACY_MODULES):
                raise ValueError(f"历史归档源 {k!r} 无公开入口，请先绑定公开地址后再启用")
            raise KeyError(f"未知的视频源：{k!r}")
        store.setdefault("toggles", {})[k] = bool(enabled)
        if custom_idx >= 0:
            customs[custom_idx] = {**customs[custom_idx], "enabled": bool(enabled)}
            store["custom_sources"] = customs
        _write_store(store)


def _generate_custom_key(title: str, url: str) -> str:
    slug = _KEY_SLUG_RE.sub("-", str(title or "").strip().lower()).strip("-")[:18]
    digest = hashlib.sha1(f"{title}|{url}".encode("utf-8")).hexdigest()[:6]
    return f"custom_{slug}_{digest}" if slug else f"custom_{digest}"


def add_custom_source(
    title: str,
    url: str,
    *,
    kind: str = "auto",
    key: str | None = None,
    allow_loopback_for_tests: bool = False,
) -> VhubSourceEntry:
    """Validate, register, and persist a custom MacCMS VOD JSON or public web source."""
    _ensure_defaults_registered()
    clean_title = str(title or "").strip()
    if not clean_title:
        raise ValueError("源名称不能为空")
    safe_url = validate_vhub_url(url, allow_loopback_for_tests=allow_loopback_for_tests)
    resolved_kind = _detect_custom_kind(safe_url, kind)

    raw_key = str(key or "").strip()
    resolved_key = raw_key if raw_key else _generate_custom_key(clean_title, safe_url)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", resolved_key):
        raise ValueError("源标识仅支持字母、数字、下划线和连字符")

    with _REGISTRY_LOCK:
        if resolved_key in _BUILTIN_REGS:
            raise ValueError(f"内置源标识不可覆盖：{resolved_key!r}")
        store = _read_store()
        customs = [
            r for r in (store.get("custom_sources") or []) if isinstance(r, dict) and r.get("key") != resolved_key
        ]
        record: dict[str, Any] = {
            "key": resolved_key,
            "title": clean_title[:48],
            "url": safe_url,
            "kind": resolved_kind,
            "enabled": True,
        }
        if allow_loopback_for_tests:
            record["allow_loopback_for_tests"] = True
        customs.append(record)
        store["custom_sources"] = customs
        store.setdefault("toggles", {})[resolved_key] = True
        _write_store(store)
        adapter = _make_custom_adapter(record, allow_loopback=allow_loopback_for_tests)

    req_we = _adapter_requires_webengine(adapter) if adapter is not None else False
    reason = "自定义 MacCMS VOD JSON 源" if resolved_kind == "custom_maccms" else "自定义公开网页源"
    return VhubSourceEntry(
        key=resolved_key,
        title=clean_title[:48],
        kind=resolved_kind,
        enabled=True,
        entry_url=safe_url,
        requires_webengine=req_we,
        reason=reason,
        latency_ms=_HEALTH.latency_ms(resolved_key),
    )


def remove_custom_source(key: str) -> bool:
    """Remove a custom source by key; built-in sources cannot be removed."""
    _ensure_defaults_registered()
    k = str(key or "").strip()
    if not k:
        return False
    with _REGISTRY_LOCK:
        if k in _BUILTIN_REGS:
            return False
        store = _read_store()
        before = list(store.get("custom_sources") or [])
        after = [r for r in before if not (isinstance(r, dict) and r.get("key") == k)]
        if len(after) == len(before):
            return False
        store["custom_sources"] = after
        toggles = store.get("toggles")
        if isinstance(toggles, dict):
            toggles.pop(k, None)
        _write_store(store)
        for ck in [c for c in _CUSTOM_ADAPTER_CACHE if c[0] == k]:
            _CUSTOM_ADAPTER_CACHE.pop(ck, None)
        _HEALTH.reset(k)
        return True


def probe_source_latency(
    key: str,
    *,
    timeout: float = 6.0,
    session: Any = None,
    allow_loopback_for_tests: bool = False,
) -> tuple[bool, int, str]:
    """Probe reachability and latency (ms) of ``key`` across its mirrors."""
    adapter = get_adapter(key)
    if adapter is None:
        return (False, 0, "未找到该视频源")

    allow_lb = bool(allow_loopback_for_tests or getattr(adapter, "_allow_loopback_for_tests", False))
    mirrors = _HEALTH.ordered_mirrors(key, adapter.mirrors or (adapter.active_base,))
    if not mirrors:
        return (False, 0, "缺少有效站点地址")

    last_err = "连接失败"
    last_ms = 0
    for mirror in mirrors:
        probe_url = adapter.build_list_url(page=1, base=mirror)
        try:
            safe_url = validate_vhub_url(probe_url, allow_loopback_for_tests=allow_lb)
        except ValueError as exc:
            last_err = str(exc)
            continue

        t0 = time.monotonic()
        try:
            resp = vhub_http_get(
                safe_url,
                headers={"User-Agent": DEFAULT_DESKTOP_UA},
                timeout=timeout,
                session=session,
                is_maccms=is_maccms_endpoint(safe_url, adapter),
            )
            try:
                status = int(getattr(resp, "status_code", 0) or 0)
                sample = b""
                for chunk in resp.iter_content(8192):
                    if chunk:
                        sample += chunk
                        if len(sample) >= 8192:
                            break
            finally:
                close = getattr(resp, "close", None)
                if callable(close):
                    close()
            elapsed_ms = max(1, int((time.monotonic() - t0) * 1000))
            last_ms = elapsed_ms

            if 200 <= status < 400:
                _HEALTH.record_success(key, mirror, elapsed_ms)
                return (True, elapsed_ms, "可用")

            sample_text = sample.decode("utf-8", errors="ignore")
            challenge = detect_challenge_kind(sample_text, status_code=status)
            if challenge is not None and _adapter_requires_webengine(adapter):
                _HEALTH.record_success(key, mirror, elapsed_ms)
                return (True, elapsed_ms, "可达（需站点验证）")

            last_err = f"HTTP {status}"
            _HEALTH.record_failure(key, mirror, last_err)
        except Exception as exc:  # noqa: BLE001
            last_ms = max(1, int((time.monotonic() - t0) * 1000))
            last_err = str(exc)[:120] or "网络错误"
            _HEALTH.record_failure(key, mirror, last_err)
    return (False, last_ms, last_err)


def _is_valid_image_magic(data: bytes) -> bool:
    if len(data) < 6:
        return False
    if data[:3] == b"\xff\xd8\xff":  # JPEG
        return True
    if data[:8] == b"\x89PNG\r\n\x1a\n":  # PNG
        return True
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":  # WebP
        return True
    if data[:6] in (b"GIF87a", b"GIF89a"):  # GIF
        return True
    return False


def fetch_cover_bytes(
    cover_url: str,
    headers: dict[str, str] | None = None,
    stop: Callable[[], bool] | None = None,
    *,
    session: Any = None,
    allow_loopback_for_tests: bool = False,
) -> bytes:
    """Download one cover image with compliance/SSRF validation and magic-byte verification.

    Uses ``trust_env=False``, 10 s timeout, 4 MB cap, and verifies JPEG / PNG /
    WebP / GIF signatures before returning bytes.
    """
    safe_url = validate_vhub_url(cover_url, allow_loopback_for_tests=allow_loopback_for_tests)
    if stop is not None and stop():
        raise RuntimeError("封面加载已取消")

    req_headers: dict[str, str] = {
        "User-Agent": DEFAULT_DESKTOP_UA,
        "Accept": "image/avif,image/webp,image/*;q=0.8,*/*;q=0.8",
    }
    if headers:
        req_headers.update({str(k): str(v) for k, v in headers.items() if k and v is not None})

    resp = vhub_http_get(
        safe_url,
        headers=req_headers,
        timeout=COVER_TIMEOUT_S,
        session=session,
        is_maccms=False,
    )
    try:
        raise_for_status = getattr(resp, "raise_for_status", None)
        if callable(raise_for_status):
            raise_for_status()
        final_url = str(getattr(resp, "url", "") or safe_url)
        if final_url and final_url != safe_url:
            validate_vhub_url(final_url, allow_loopback_for_tests=allow_loopback_for_tests)
        chunks: list[bytes] = []
        total = 0
        for chunk in resp.iter_content(64 * 1024):
            if stop is not None and stop():
                raise RuntimeError("封面加载已取消")
            if chunk:
                chunks.append(chunk)
                total += len(chunk)
                if total >= MAX_COVER_BYTES:
                    break
        body = b"".join(chunks)
    finally:
        close = getattr(resp, "close", None)
        if callable(close):
            close()

    if not _is_valid_image_magic(body):
        host = (urlsplit(safe_url).hostname or "")[:64]
        raise ValueError(f"vhub_registry: 非有效图片数据（{host}）")
    return body


# ---------------------------------------------------------------------- Cross-source quick line switcher

_ALT_BRACKET_TAG_RE = re.compile(r"[\[\(【（][^\]\)】）]{1,24}[\]\)】）]")
_ALT_NOISE_TOKENS_RE = re.compile(
    r"(?:2160p|1440p|1080p|720p|480p|360p|4k|uhd|fhd|hd|hls|m3u8|mp4|"
    r"中文字幕|双语字幕|高清版|高清|正片|无码破解|无码|破解|国语|原画|线路\d*)",
    re.IGNORECASE,
)
_ALT_NON_ALNUM_RE = re.compile(r"[\W_]+", re.UNICODE)


@dataclass(frozen=True)
class VhubAlternateSource:
    """One healthy alternate mirror match discovered across active portal sources."""

    site_key: str
    site_title: str
    item: VhubVideoItem
    match_kind: str  # "code" | "title"
    score: float
    latency_ms: int | None = None
    healthy: bool = True


def _compact_code(code: str) -> str:
    return re.sub(r"[^A-Z0-9]+", "", str(code or "").upper())


def normalize_vhub_match_code(text: str) -> str:
    """Extract and normalize a canonical catalog code (e.g. ``ABC-123``) from text or URL."""
    raw = unicodedata.normalize("NFKC", str(text or "")).strip()
    if not raw:
        return ""
    return extract_av_code(raw)


def normalize_vhub_match_title(text: str, *, strip_code: str = "") -> str:
    """Normalize a video title for cross-source matching (strip quality/tag noise, punctuation, case)."""
    s = unicodedata.normalize("NFKC", str(text or "")).strip()
    if not s:
        return ""
    s = _ALT_BRACKET_TAG_RE.sub(" ", s)
    s = _ALT_NOISE_TOKENS_RE.sub(" ", s)
    if strip_code:
        code_norm = str(strip_code).strip()
        if code_norm:
            s = re.sub(re.escape(code_norm), " ", s, flags=re.IGNORECASE)
            compact = _compact_code(code_norm)
            if compact:
                s = re.sub(re.escape(compact), " ", s, flags=re.IGNORECASE)
    return _ALT_NON_ALNUM_RE.sub("", s).lower()


def _clean_alternate_query(raw_title: str) -> str:
    s = unicodedata.normalize("NFKC", str(raw_title or "")).strip()
    if not s:
        return ""
    s = _ALT_BRACKET_TAG_RE.sub(" ", s)
    s = _ALT_NOISE_TOKENS_RE.sub(" ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:36]


def _char_bigram_jaccard(a: str, b: str) -> float:
    if len(a) < 2 or len(b) < 2:
        return 0.0
    sa = {a[i : i + 2] for i in range(len(a) - 1)}
    sb = {b[i : i + 2] for i in range(len(b) - 1)}
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / float(len(sa | sb))


def _score_vhub_alternate(
    target_code: str,
    target_title_norm: str,
    target_stem_norm: str,
    cand: VhubVideoItem,
) -> tuple[str, float] | None:
    if cand is None:
        return None
    cand_title = str(getattr(cand, "title", "") or "").strip()
    cand_badge = str(getattr(cand, "badge", "") or "").strip()
    if not cand_title or not is_compliant_vhub_text(cand_title) or not is_compliant_vhub_text(cand_badge):
        return None

    cand_code = (
        normalize_vhub_match_code(str(getattr(cand, "code", "") or ""))
        or normalize_vhub_match_code(cand_title)
        or normalize_vhub_match_code(str(getattr(cand, "url", "") or ""))
    )
    if target_code and cand_code and _compact_code(target_code) == _compact_code(cand_code):
        return ("code", 1.0)

    cand_title_norm = normalize_vhub_match_title(cand_title)
    cand_stem_norm = normalize_vhub_match_title(cand_title, strip_code=cand_code) if cand_code else cand_title_norm
    if not cand_title_norm:
        return None

    best_score = 0.0
    pairs: list[tuple[str, str]] = []
    if target_title_norm:
        pairs.append((target_title_norm, cand_title_norm))
    if target_stem_norm and cand_stem_norm:
        pairs.append((target_stem_norm, cand_stem_norm))

    for lhs, rhs in pairs:
        if not lhs or not rhs:
            continue
        if lhs == rhs and len(lhs) >= 3:
            best_score = max(best_score, 0.96)
            continue
        short_len = min(len(lhs), len(rhs))
        if short_len >= 4 and (lhs in rhs or rhs in lhs):
            coverage = short_len / float(max(len(lhs), len(rhs)))
            best_score = max(best_score, min(0.92, 0.78 + 0.14 * coverage))
            continue
        if short_len >= 4:
            seq_ratio = SequenceMatcher(None, lhs, rhs).ratio()
            bi_ratio = _char_bigram_jaccard(lhs, rhs)
            best_score = max(best_score, seq_ratio, bi_ratio)

    if best_score >= 0.62:
        return ("title", round(best_score, 3))
    return None


def find_alternate_vhub_sources(
    target: Any,
    *,
    exclude_site_key: str = "",
    code: str = "",
    sources: Sequence[VhubSourceEntry] | None = None,
    lite_mode: bool = False,
    max_sources: int = 12,
    max_results: int = 8,
    timeout_s: float = 3.0,
    max_workers: int = 8,
    stop: Callable[[], bool] | None = None,
    cookies_fn: Callable[[str], dict[str, str] | None] | None = None,
    prefer_healthy: bool = True,
) -> list[VhubAlternateSource]:
    """Find healthy alternate portal mirrors matching ``target`` by normalized code or title.

    Queries active enabled portal sources concurrently (excluding stalled/cooldown
    mirrors when ``prefer_healthy=True`` and excluding ``exclude_site_key``),
    validates returned URLs against SSRF/compliance rules, and keeps all results
    strictly in memory (zero disk writes).
    """
    raw_title = ""
    raw_code = str(code or "").strip()
    raw_url = ""
    eff_exclude = str(exclude_site_key or "").strip()

    if isinstance(target, str):
        raw_title = target.strip()
    elif isinstance(target, dict):
        raw_title = str(target.get("title") or "").strip()
        raw_code = raw_code or str(target.get("code") or "").strip()
        raw_url = str(target.get("url") or "").strip()
        eff_exclude = eff_exclude or str(target.get("site_key") or "").strip()
    elif target is not None:
        raw_title = str(getattr(target, "title", "") or "").strip()
        raw_code = raw_code or str(getattr(target, "code", "") or "").strip()
        raw_url = str(getattr(target, "url", "") or "").strip()
        eff_exclude = eff_exclude or str(getattr(target, "site_key", "") or "").strip()

    target_code = (
        normalize_vhub_match_code(raw_code)
        or normalize_vhub_match_code(raw_title)
        or normalize_vhub_match_code(raw_url)
    )
    target_title_norm = normalize_vhub_match_title(raw_title)
    target_stem_norm = normalize_vhub_match_title(raw_title, strip_code=target_code) if target_code else target_title_norm
    query_kw = target_code or _clean_alternate_query(raw_title)
    if not query_kw:
        return []
    if stop is not None and stop():
        return []

    pool = list(sources) if sources is not None else active_sources(lite_mode=lite_mode)
    candidate_rows: list[tuple[tuple[int, int, int, int, int, int], VhubSourceEntry, VhubSiteAdapter, bool]] = []
    seen_keys: set[str] = set()

    for idx, entry in enumerate(pool):
        key = str(getattr(entry, "key", "") or "").strip()
        if not key or key == eff_exclude or key in seen_keys:
            continue
        if not getattr(entry, "enabled", True):
            continue
        kind = str(getattr(entry, "kind", "") or "").strip().lower()
        if kind in ("archived", "archived_legacy", "legacy", "off"):
            continue
        adapter = get_adapter(key)
        if adapter is None:
            continue
        req_we = _adapter_requires_webengine(adapter) or bool(getattr(entry, "requires_webengine", False))
        if lite_mode and req_we:
            continue
        seen_keys.add(key)

        mirrors = tuple(getattr(adapter, "mirrors", ()) or ())
        best_m = (_HEALTH.best_mirror(key, mirrors) if mirrors else "") or str(getattr(entry, "entry_url", "") or "")
        in_cooldown = bool(best_m and _HEALTH.is_in_cooldown(key, best_m))
        fails = _HEALTH.failure_count(key, best_m) if best_m else 0
        if prefer_healthy and in_cooldown:
            continue

        measured = _HEALTH.latency_ms(key)
        if measured is None and getattr(entry, "latency_ms", None):
            try:
                measured = int(entry.latency_ms)
            except (TypeError, ValueError):
                measured = None
        has_measured = 0 if (measured is not None and measured > 0) else 1
        eff_lat = (
            int(measured)
            if (measured is not None and measured > 0)
            else _MACCMS_BASELINE_LATENCY_MS.get(key, 2400 if req_we else 1400 + idx)
        )
        rank = (1 if in_cooldown else 0, 1 if req_we else 0, fails, has_measured, eff_lat, idx)
        candidate_rows.append((rank, entry, adapter, not in_cooldown))

    if not candidate_rows:
        return []

    candidate_rows.sort(key=lambda r: r[0])
    limit_sources = max(1, int(max_sources or 12))
    limit_results = max(1, int(max_results or 8))
    selected = candidate_rows[:limit_sources]

    budget_s = max(0.1, float(timeout_s or 3.0))
    deadline = time.monotonic() + budget_s
    cancel_ev = threading.Event()

    def _stopped() -> bool:
        return bool(cancel_ev.is_set() or (stop is not None and stop()) or time.monotonic() >= deadline)

    def _probe_one(entry: VhubSourceEntry, adapter: VhubSiteAdapter, is_healthy: bool) -> VhubAlternateSource | None:
        if _stopped():
            return None
        key = entry.key
        title = str(getattr(entry, "title", "") or getattr(adapter, "title", "") or key).strip()
        mirrors = tuple(getattr(adapter, "mirrors", ()) or ())
        best_base = (_HEALTH.best_mirror(key, mirrors) if mirrors else "") or str(getattr(adapter, "active_base", "") or "")
        prev_ok = _HEALTH.success_count(key)
        prev_fails = _HEALTH.failure_count(key, best_base) if best_base else 0
        allow_lb = bool(getattr(adapter, "_allow_loopback_for_tests", False))

        cookies: dict[str, str] | None = None
        if callable(cookies_fn):
            try:
                search_u = adapter.build_search_url(query_kw, page=1)
                cookies = cookies_fn(search_u) or None
            except Exception:  # noqa: BLE001
                cookies = None

        t0 = time.perf_counter()
        try:
            page_obj = adapter.fetch_catalog(category="", page=1, query=query_kw, cookies=cookies, stop=_stopped)
            elapsed_ms = max(1, int(round((time.perf_counter() - t0) * 1000.0)))
            if _HEALTH.success_count(key) == prev_ok:
                _HEALTH.record_success(key, best_base, elapsed_ms)
        except Exception as exc:  # noqa: BLE001 - isolate failing alternate mirror
            if not _stopped() and best_base and _HEALTH.failure_count(key, best_base) == prev_fails:
                _HEALTH.record_failure(key, best_base, str(exc)[:120])
            return None

        items = tuple(getattr(page_obj, "items", ()) or ())
        best_alt: VhubAlternateSource | None = None
        best_key: tuple[int, float, int] = (-1, -1.0, -1)

        for raw_item in items:
            scored = _score_vhub_alternate(target_code, target_title_norm, target_stem_norm, raw_item)
            if scored is None:
                continue
            match_kind, score = scored
            cand_url = str(getattr(raw_item, "url", "") or "").strip()
            direct_u = str(getattr(raw_item, "direct_play_url", "") or "").strip()
            try:
                if cand_url:
                    validate_vhub_url(cand_url, allow_loopback_for_tests=allow_lb)
                if direct_u:
                    validate_vhub_url(direct_u, allow_loopback_for_tests=allow_lb)
            except ValueError:
                continue

            bound_item = raw_item
            if str(getattr(raw_item, "site_key", "") or "").strip() != key:
                try:
                    bound_item = replace(raw_item, site_key=key)
                except Exception:  # noqa: BLE001
                    bound_item = raw_item

            cand_rank = (1 if match_kind == "code" else 0, score, 1 if direct_u else 0)
            if cand_rank > best_key:
                best_key = cand_rank
                lat = _HEALTH.latency_ms(key) or elapsed_ms
                best_alt = VhubAlternateSource(
                    site_key=key,
                    site_title=title,
                    item=bound_item,
                    match_kind=match_kind,
                    score=score,
                    latency_ms=int(lat) if lat is not None else None,
                    healthy=bool(is_healthy),
                )
        return best_alt

    workers = max(1, min(int(max_workers or 8), len(selected)))
    found: list[VhubAlternateSource] = []
    executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="vhub-alt")
    try:
        futs = [executor.submit(_probe_one, entry, adapter, healthy) for _r, entry, adapter, healthy in selected]
        try:
            for fut in as_completed(futs, timeout=budget_s):
                if stop is not None and stop():
                    break
                try:
                    alt = fut.result(timeout=0)
                except Exception:  # noqa: BLE001
                    alt = None
                if alt is not None:
                    found.append(alt)
                if time.monotonic() >= deadline:
                    break
        except FuturesTimeoutError:
            pass
        finally:
            cancel_ev.set()
            for pending in futs:
                if not pending.done():
                    pending.cancel()
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    found.sort(
        key=lambda a: (
            0 if a.healthy else 1,
            0 if a.match_kind == "code" else 1,
            -float(a.score),
            0 if str(getattr(a.item, "direct_play_url", "") or "").strip() else 1,
            int(a.latency_ms) if (a.latency_ms is not None and a.latency_ms > 0) else 999999,
            a.site_key,
        )
    )
    return found[:limit_results]


_ensure_defaults_registered()

__all__ = [
    "COVER_TIMEOUT_S",
    "MAX_COVER_BYTES",
    "REGISTRY_HTTP_POOL_CONNECTIONS",
    "REGISTRY_HTTP_POOL_MAXSIZE",
    "SOURCES_FILENAME",
    "SiteHealthTracker",
    "VHUB_HTTP_POOL_CONNECTIONS",
    "VHUB_HTTP_POOL_MAXSIZE",
    "VhubAlternateSource",
    "VhubSourceEntry",
    "active_sources",
    "add_custom_source",
    "all_manageable_sources",
    "create_builtin_adapters",
    "fastest_maccms_source",
    "fetch_cover_bytes",
    "find_alternate_vhub_sources",
    "get_adapter",
    "get_vhub_http_session",
    "get_vhub_registry_session",
    "health_tracker",
    "normalize_vhub_match_code",
    "normalize_vhub_match_title",
    "probe_source_latency",
    "register_builtin_adapter",
    "reload_registry",
    "remove_custom_source",
    "reset_registry",
    "set_source_enabled",
    "sources_path",
    "top_fast_maccms_sources",
]
