"""Source registry, mirror health tracking, cover loader, and persistence for 聚合视频 (vhub).

User toggles and custom sources persist in ``<app_dir>/vhub_sources.json``.
``active_sources()`` strictly returns ONLY active playable sources (zero dead
"停用" chips on the primary source strip), while ``all_manageable_sources()``
exposes built-in, custom, and archived-legacy entries for the 「源管理」 drawer.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
from typing import Any
from urllib.parse import urlsplit

from .settings import app_dir
from .vhub_models import (
    DEFAULT_DESKTOP_UA,
    DEFAULT_HTTP_TIMEOUT,
    VhubSiteAdapter,
    detect_challenge_kind,
    is_maccms_endpoint,
    validate_vhub_url,
    vhub_http_get,
)
from .vhub_modules import ARCHIVED_LEGACY_MODULES
from .vhub_sites import (
    GenericWebSiteAdapter,
    MacCmsVodAdapter,
    create_builtin_adapters,
)

logger = logging.getLogger(__name__)

SOURCES_FILENAME = "vhub_sources.json"
SOURCES_SCHEMA = 1
MAX_COVER_BYTES = 4 * 1024 * 1024
COVER_TIMEOUT_S: tuple[float, float] = DEFAULT_HTTP_TIMEOUT

_KEY_SLUG_RE = re.compile(r"[^a-z0-9_-]+")
_MACCMS_URL_HINT_RE = re.compile(r"(?:/provide/vod|/api\.php|/api/json\.php|/at/json|[?&]ac=(?:list|detail))", re.IGNORECASE)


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
}


def _ensure_defaults_registered() -> None:
    with _REGISTRY_LOCK:
        for adapter in create_builtin_adapters():
            if adapter.key not in _BUILTIN_REGS:
                register_builtin_adapter(
                    adapter,
                    default_enabled=True,
                    reason=_BUILTIN_REASONS.get(adapter.key, ""),
                )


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
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": SOURCES_SCHEMA,
        "toggles": dict(store.get("toggles") or {}),
        "custom_sources": list(store.get("custom_sources") or []),
    }
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    _invalidate_store_cache()


def _detect_custom_kind(url: str, requested_kind: str) -> str:
    req = str(requested_kind or "auto").strip().lower()
    if req in ("custom_maccms", "maccms", "maccms_json", "json", "vod"):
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


def reload_registry() -> None:
    """Clear cached custom adapters, store cache, and health metrics and re-verify defaults."""
    with _REGISTRY_LOCK:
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


_ensure_defaults_registered()

__all__ = [
    "COVER_TIMEOUT_S",
    "MAX_COVER_BYTES",
    "SOURCES_FILENAME",
    "SiteHealthTracker",
    "VhubSourceEntry",
    "active_sources",
    "add_custom_source",
    "all_manageable_sources",
    "fetch_cover_bytes",
    "get_adapter",
    "health_tracker",
    "probe_source_latency",
    "register_builtin_adapter",
    "reload_registry",
    "remove_custom_source",
    "set_source_enabled",
    "sources_path",
]
