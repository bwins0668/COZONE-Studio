"""Static security/compliance gate and 24-worker live health prober for COZONE's 6 built-in source pools.

Scans all six repository built-in resource pools:
1. ``cinema``       — ``cozone.core.cinema_sources.default_cinema_sources()``
2. ``live``         — ``cozone.core.live_catalog`` built-in streams/playlists + ``cozone.core.live_epg`` guides
3. ``music_radio``  — ``cozone.core.free_music_hub`` endpoints/podcasts/playlists + optional
                      ``cozone.core.cnhifi_music_provider.BUILTIN_AUDIOPHILE_RADIOS``
4. ``ebook``        — ``cozone.core.ebook_hub.EbookHubService().list_sources()``
5. ``netdisk``      — ``cozone.core.netdisk_search_store.default_netdisk_sources()`` +
                      ``curated_netdisk_source_presets()`` (deduplicated, excluding local self-hosted templates)
6. ``portal_media`` — ``cozone.core.vhub_registry.all_manageable_sources()`` non-archived entries +
                      dynamic online comic sources from ``cozone.core.comic_open_sources`` /
                      ``cozone.gui.studio.comic_section`` (emitted under neutral ``portal_media`` keys)

Modes:
- ``audit-static --out <json> [--min-counts cinema=50,ebook=85,netdisk=28,live=260,vhub=60,comic=8]``
- ``probe-live --workers 24 --timeout 3.0 --out <json>``
"""
from __future__ import annotations

import argparse
import ast
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import importlib
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import ssl
import sys
import tempfile
import time
from typing import Any, Callable, Iterable, Sequence
import urllib.error
from urllib.parse import urljoin, urlsplit, urlunsplit
import urllib.request

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.release_gate import FORBIDDEN_DISCLOSURE_RE  # noqa: E402

POOL_NAMES: tuple[str, ...] = (
    "cinema",
    "live",
    "music_radio",
    "ebook",
    "netdisk",
    "portal_media",
)

_MIN_COUNT_KEY_ALIASES: dict[str, str] = {
    "cinema": "cinema",
    "live": "live",
    "live_channels": "live_channels",
    "live_playlists": "live_playlists",
    "live_epg": "live_epg",
    "music": "music_radio",
    "music_radio": "music_radio",
    "ebook": "ebook",
    "ebooks": "ebook",
    "netdisk": "netdisk",
    "portal_media": "portal_media",
    "portal_video": "portal_video",
    "vhub": "portal_video",
    "comic": "comic",
    "comics": "comic",
}

_LOCAL_NETDISK_TEMPLATE_IDS: frozenset[str] = frozenset({"pansou_local", "preset_panseek_local"})
_NON_ONLINE_COMIC_KEYS: frozenset[str] = frozenset({"local", "all", "shelf", "none", ""})
_IGNORED_COMIC_CORE_MODULES: frozenset[str] = frozenset(
    {
        "comic_downloads",
        "comic_local",
        "comic_models",
        "comic_store",
    }
)
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_NAT64_NET = ipaddress.ip_network("64:ff9b::/96")
_TEMPLATE_TOKEN_RE = re.compile(r"\{\{[^{}]+\}\}|\{[^{}]+\}")
_NUMERIC_LABEL_RE = re.compile(r"^(?:0x[0-9a-f]+|0[0-7]+|[0-9]+)$", re.IGNORECASE)
_URL_REDACT_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_PROBE_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36 COZONE-Gate/1.1"
)
_MAX_PROBE_BYTES = 4096
_MAX_PROBE_REDIRECTS = 3


class SourcePoolGateError(RuntimeError):
    """Raised when source pool static audit or live probe threshold validation fails."""


@dataclass(frozen=True)
class PoolSourceItem:
    """Normalized representation of a single built-in source across any of the 6 pools."""

    pool: str
    subpool: str
    source_id: str
    name: str
    enabled: bool
    urls: tuple[str, ...]
    note: str = ""
    sensitive_surface: bool = False

    def public_id(self) -> str:
        """Return a neutral, log-safe identifier (anonymizing sensitive portal video keys)."""
        raw = str(self.source_id or "").strip()
        if not self.sensitive_surface:
            return raw
        digest = hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:10]
        return f"pm_video_{digest}"


@dataclass(frozen=True)
class ProbeOutcome:
    """Result of probing a single ``PoolSourceItem``."""

    pool: str
    subpool: str
    public_id: str
    ok: bool
    latency_ms: float | None
    elapsed_ms: float
    status_code: int
    detail: str = ""


def _public_id_for(pool: str, subpool: str, raw_id: str, *, sensitive: bool = False) -> str:
    if sensitive or (pool == "portal_media" and subpool == "portal_video"):
        digest = hashlib.sha256(str(raw_id).encode("utf-8", errors="replace")).hexdigest()[:10]
        return f"pm_video_{digest}"
    safe = FORBIDDEN_DISCLOSURE_RE.sub("[REDACTED]", str(raw_id or ""))
    return safe


def _sanitize_public_text(text: str) -> str:
    cleaned = " ".join(str(text or "").split())
    cleaned = _URL_REDACT_RE.sub("[url]", cleaned)
    cleaned = FORBIDDEN_DISCLOSURE_RE.sub("[REDACTED]", cleaned)
    return cleaned[:200]


def write_json_report(path: Path, payload: dict[str, Any]) -> None:
    """Atomically write UTF-8 LF JSON report after verifying zero forbidden disclosure leaks."""
    serialized = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    leaks = FORBIDDEN_DISCLOSURE_RE.findall(serialized)
    if leaks:
        raise SourcePoolGateError("公开审计报告序列化结果命中禁词拦截，已中止落盘")
    target = path.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(serialized.encode("utf-8"))
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_path, target)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _prepare_url_for_parse(raw_url: str, *, for_probe: bool = False) -> tuple[str | None, str]:
    """Validate basic string hygiene and expand benign path/query placeholders."""
    if not isinstance(raw_url, str):
        return None, "URL 非字符串"
    text = raw_url.strip()
    if not text:
        return None, "URL 为空"
    if len(text) > 4096:
        return None, "URL 长度超过上限"
    if "\\" in text or any(ord(ch) <= 32 or ord(ch) == 127 for ch in text):
        return None, "URL 含控制字符、空白或反斜杠"

    scheme_sep = text.find("://")
    if scheme_sep <= 0:
        return None, "缺少协议头 (http/https)"
    after_scheme = text[scheme_sep + 3 :]
    slash_pos = after_scheme.find("/")
    q_pos = after_scheme.find("?")
    cut_candidates = [p for p in (slash_pos, q_pos) if p >= 0]
    auth_end = min(cut_candidates) if cut_candidates else len(after_scheme)
    authority = after_scheme[:auth_end]
    tail = after_scheme[auth_end:]
    if "{" in authority or "}" in authority or "{" in text[:scheme_sep] or "}" in text[:scheme_sep]:
        return None, "协议或主机名不得包含模板占位符"

    def _sub_token(match: re.Match[str]) -> str:
        tok = match.group(0).lower()
        if "page" in tok:
            return "1"
        return "test" if for_probe else "cozone"

    safe_tail = _TEMPLATE_TOKEN_RE.sub(_sub_token, tail)
    # Strip trailing Legado comment/options after comma if any (e.g. 'https://example.com/search,{"method":"POST"}')
    if ",{" in safe_tail:
        safe_tail = safe_tail.split(",{", 1)[0]
    return f"{text[:scheme_sep]}://{authority}{safe_tail}", ""


def _is_non_public_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> tuple[bool, str]:
    target = addr.ipv4_mapped if (addr.version == 6 and addr.ipv4_mapped is not None) else addr
    if target.version == 6:
        if target.is_site_local or target.sixtofour is not None or target.teredo is not None or target in _NAT64_NET:
            return True, "IPv6 过渡或站点本地非公网地址"
    if target.version == 4 and target in _CGNAT_NET:
        return True, "CGNAT 保留共享地址段 (100.64.0.0/10)"
    if target.is_loopback:
        return True, "回环地址 (loopback)"
    if target.is_private:
        return True, "私网地址 (private)"
    if target.is_link_local:
        return True, "链路本地/元数据地址 (link-local)"
    if target.is_multicast:
        return True, "组播地址 (multicast)"
    if target.is_unspecified:
        return True, "未指定地址 (0.0.0.0/::)"
    if target.is_reserved or not target.is_global:
        return True, "保留或非全局公网 IP 地址"
    return False, ""


def validate_static_remote_url(raw_url: str) -> tuple[bool, str, str]:
    """Offline static validation for HTTP(S) syntax and zero private/loopback SSRF risk.

    Returns ``(ok, violation_kind, reason)`` where ``violation_kind`` is ``""``,
    ``"invalid_url"``, or ``"ssrf"``.
    """
    prepared, prep_err = _prepare_url_for_parse(raw_url, for_probe=False)
    if prepared is None:
        return False, "invalid_url", prep_err

    try:
        parsed = urlsplit(prepared)
        port = parsed.port
    except ValueError:
        return False, "invalid_url", "URL 语法或端口解析失败"

    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return False, "invalid_url", f"非法协议 {scheme!r}（仅允许 http/https）"
    if parsed.username is not None or parsed.password is not None:
        return False, "invalid_url", "URL 禁止内嵌用户名或密码凭据"
    if port is not None and not (1 <= port <= 65535):
        return False, "invalid_url", "URL 端口超出有效范围"

    raw_host = parsed.hostname or ""
    if "%" in raw_host:
        return False, "ssrf", "禁止带作用域标识的 IPv6 地址"
    host = raw_host.rstrip(".").strip().lower()
    if not host or len(host) > 253:
        return False, "invalid_url", "缺少有效主机名"

    if host in ("localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"):
        return False, "ssrf", "禁止指向 localhost 回环主机"
    if host.endswith((".localhost", ".local", ".internal", ".lan", ".home.arpa", ".intranet", ".corp", ".onion")):
        return False, "ssrf", "禁止指向内网、本地或暗网域名后缀"

    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        is_bad, reason = _is_non_public_ip(ip_obj)
        if is_bad:
            return False, "ssrf", reason
        return True, "", ""

    try:
        ascii_host = host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return False, "invalid_url", "IDNA 域名编码无效"

    labels = ascii_host.split(".")
    if all(_NUMERIC_LABEL_RE.fullmatch(lbl or "") for lbl in labels):
        return False, "ssrf", "禁止混淆十进制/八进制/十六进制 IP 主机名"
    if len(labels) < 2:
        return False, "ssrf", "禁止无顶级域的单标签内网主机名"
    if any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", lbl) for lbl in labels):
        return False, "invalid_url", "域名标签包含非法字符"
    if not any("a" <= ch <= "z" for ch in labels[-1]):
        return False, "invalid_url", "顶级域标签无效"
    return True, "", ""


def _dedup_preserve_order(values: Iterable[str]) -> tuple[str, ...]:
    out: list[str] = []
    seen: set[str] = set()
    for val in values:
        s = str(val or "").strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return tuple(out)


def _extract_dynamic_source_item(
    raw: Any,
    *,
    pool: str,
    subpool: str,
    fallback_prefix: str,
    index: int,
    sensitive_surface: bool = False,
) -> PoolSourceItem | None:
    """Universal adapter extracting ``PoolSourceItem`` from a dataclass, dict, Provider, class, or tuple."""
    if raw is None or isinstance(raw, (bool, int, float)):
        return None

    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        return PoolSourceItem(
            pool=pool,
            subpool=subpool,
            source_id=f"{fallback_prefix}_{index}",
            name=f"{fallback_prefix}_{index}",
            enabled=True,
            urls=(s,),
            sensitive_surface=sensitive_surface,
        )

    if isinstance(raw, dict):
        sid = ""
        for k in ("id", "source_id", "key", "card_id", "station_id", "radio_id", "slug", "code"):
            val = str(raw.get(k) or "").strip()
            if val:
                sid = val
                break
        name = ""
        for k in ("name", "title", "source_name", "bookSourceName", "label"):
            val = str(raw.get(k) or "").strip()
            if val:
                name = val
                break
        urls_raw: list[str] = []
        for k in (
            "url",
            "endpoint",
            "entry_url",
            "stream_url",
            "rss_url",
            "playlist_url",
            "base_url",
            "api_url",
            "site_url",
            "bookSourceUrl",
            "homepage",
            "feed_url",
            "root",
        ):
            v = raw.get(k)
            if isinstance(v, str) and v.strip():
                urls_raw.append(v.strip())
        for seq_k in ("urls", "mirrors", "endpoints", "stream_urls", "playlist_urls", "backup_urls"):
            seq_v = raw.get(seq_k)
            if isinstance(seq_v, (list, tuple)):
                for u in seq_v:
                    if isinstance(u, str) and u.strip():
                        urls_raw.append(u.strip())
        enabled = bool(raw.get("enabled", True))
        if str(raw.get("level") or "").lower() == "off":
            enabled = False
        note = str(raw.get("note") or raw.get("description") or raw.get("reason") or raw.get("subtitle") or "")
        final_id = sid or (name if name and re.fullmatch(r"[A-Za-z0-9_.-]+", name) else f"{fallback_prefix}_{index}")
        return PoolSourceItem(
            pool=pool,
            subpool=subpool,
            source_id=final_id,
            name=name or final_id,
            enabled=enabled,
            urls=_dedup_preserve_order(urls_raw),
            note=note,
            sensitive_surface=sensitive_surface,
        )

    if isinstance(raw, (tuple, list)):
        if not raw:
            return None
        str_parts = [str(x).strip() for x in raw if isinstance(x, str) and str(x).strip()]
        url_parts = [p for p in str_parts if "://" in p]
        non_url_parts = [p for p in str_parts if "://" not in p]
        if not url_parts and len(raw) >= 2 and isinstance(raw[1], (dict, object)) and not isinstance(raw[1], str):
            sub_item = _extract_dynamic_source_item(
                raw[1],
                pool=pool,
                subpool=subpool,
                fallback_prefix=fallback_prefix,
                index=index,
                sensitive_surface=sensitive_surface,
            )
            if sub_item is not None and isinstance(raw[0], str) and raw[0].strip():
                return PoolSourceItem(
                    pool=pool,
                    subpool=subpool,
                    source_id=raw[0].strip(),
                    name=sub_item.name or raw[0].strip(),
                    enabled=sub_item.enabled,
                    urls=sub_item.urls,
                    note=sub_item.note,
                    sensitive_surface=sensitive_surface,
                )
            return sub_item
        sid = non_url_parts[0] if non_url_parts else f"{fallback_prefix}_{index}"
        name = non_url_parts[1] if len(non_url_parts) >= 2 else sid
        return PoolSourceItem(
            pool=pool,
            subpool=subpool,
            source_id=sid,
            name=name,
            enabled=True,
            urls=_dedup_preserve_order(url_parts),
            sensitive_surface=sensitive_surface,
        )

    # Class or object instance (including dataclasses and ProviderInfo-bearing adapters)
    info_obj = getattr(raw, "info", None)
    sid = ""
    for attr in ("id", "source_id", "key", "card_id", "station_id", "radio_id", "SOURCE_ID", "KEY", "slug"):
        v = getattr(raw, attr, None)
        if isinstance(v, str) and v.strip():
            sid = v.strip()
            break
    if not sid and info_obj is not None:
        v = getattr(info_obj, "id", None)
        if isinstance(v, str) and v.strip():
            sid = v.strip()
    if not sid and isinstance(raw, type):
        cls_name = raw.__name__
        for suf in ("ComicSource", "Source", "Provider", "Adapter"):
            if cls_name.endswith(suf) and len(cls_name) > len(suf):
                cls_name = cls_name[: -len(suf)]
                break
        sid = cls_name.lower()

    name = ""
    for attr in ("name", "title", "label", "DISPLAY_NAME", "TITLE", "NAME"):
        v = getattr(raw, attr, None)
        if isinstance(v, str) and v.strip():
            name = v.strip()
            break
    if not name and info_obj is not None:
        v = getattr(info_obj, "name", None)
        if isinstance(v, str) and v.strip():
            name = v.strip()

    urls_raw = []
    for attr in (
        "url",
        "endpoint",
        "entry_url",
        "stream_url",
        "rss_url",
        "playlist_url",
        "active_base",
        "base_url",
        "api_url",
        "site_url",
        "feed_url",
        "homepage",
        "API",
        "ROOT",
        "SITE",
        "BASE_URL",
        "ORIGIN",
        "SEARCH_API",
        "META_API",
    ):
        v = getattr(raw, attr, None)
        if isinstance(v, str) and v.strip():
            urls_raw.append(v.strip())
    if not urls_raw:
        target_cls = raw if isinstance(raw, type) else type(raw)
        for cls in getattr(target_cls, "__mro__", ()):
            cls_mod = sys.modules.get(getattr(cls, "__module__", ""))
            for mod_attr in ("API", "SITE", "ROOT", "BASE_URL"):
                mv = getattr(cls_mod, mod_attr, None) if cls_mod is not None else None
                if isinstance(mv, str) and mv.strip().startswith(("http://", "https://")):
                    urls_raw.append(mv.strip())
            if urls_raw:
                break
    if info_obj is not None:
        hp = getattr(info_obj, "homepage", None)
        if isinstance(hp, str) and hp.strip():
            urls_raw.append(hp.strip())
    for seq_attr in ("urls", "mirrors", "endpoints", "stream_urls", "playlist_urls", "BASES"):
        seq_v = getattr(raw, seq_attr, None)
        if isinstance(seq_v, (list, tuple)):
            for u in seq_v:
                if isinstance(u, str) and u.strip():
                    urls_raw.append(u.strip())

    enabled_attr = getattr(raw, "enabled", True)
    enabled = bool(enabled_attr) if isinstance(enabled_attr, bool) else True
    note = ""
    for nattr in ("note", "description", "reason", "notes", "subtitle"):
        nv = getattr(raw, nattr, None)
        if isinstance(nv, str) and nv.strip():
            note = nv.strip()
            break

    final_id = sid or f"{fallback_prefix}_{index}"
    return PoolSourceItem(
        pool=pool,
        subpool=subpool,
        source_id=final_id,
        name=name or final_id,
        enabled=enabled,
        urls=_dedup_preserve_order(urls_raw),
        note=note,
        sensitive_surface=sensitive_surface,
    )


def collect_cinema_pool() -> list[PoolSourceItem]:
    """1. ``cinema`` pool from ``cozone.core.cinema_sources.default_cinema_sources()``."""
    from cozone.core import cinema_sources

    items: list[PoolSourceItem] = []
    for idx, src in enumerate(cinema_sources.default_cinema_sources()):
        ep = str(getattr(src, "endpoint", "") or "").strip()
        items.append(
            PoolSourceItem(
                pool="cinema",
                subpool="cinema",
                source_id=str(getattr(src, "id", "") or f"cinema_{idx}").strip(),
                name=str(getattr(src, "name", "") or "").strip(),
                enabled=bool(getattr(src, "enabled", True)),
                urls=(ep,) if ep else (),
                note=str(getattr(src, "note", "") or "").strip(),
            )
        )
    return items


def collect_live_pool() -> list[PoolSourceItem]:
    """2. ``live`` pool from ``cozone.core.live_catalog`` channels/playlists + ``cozone.core.live_epg`` guides."""
    from cozone.core import live_catalog, live_epg

    items: list[PoolSourceItem] = []
    # Collect built-in LiveChannel sequences/dicts dynamically while preventing false duplicates from union aliases.
    seen_cross_container_objs: dict[str, Any] = {}
    channel_containers: list[tuple[str, Sequence[Any]]] = []

    known_seq_names = (
        "MACAU_OFFICIAL_CHANNELS",
        "MAINLAND_VERIFIED_CHANNELS",
        "JAPAN_OFFICIAL_CHANNELS",
        "FEATURED_LIVE_CHANNELS",
        "RADIO_COMPANION_CHANNELS",
    )
    visited_attrs: set[str] = set()
    for attr_name in known_seq_names:
        if hasattr(live_catalog, attr_name):
            visited_attrs.add(attr_name)
            seq = getattr(live_catalog, attr_name)
            if isinstance(seq, (tuple, list)):
                channel_containers.append((attr_name, seq))

    if hasattr(live_catalog, "REGIONAL_VERIFIED_CHANNELS"):
        visited_attrs.add("REGIONAL_VERIFIED_CHANNELS")
        reg_map = getattr(live_catalog, "REGIONAL_VERIFIED_CHANNELS")
        if isinstance(reg_map, dict):
            for reg_key, seq in reg_map.items():
                if isinstance(seq, (tuple, list)):
                    channel_containers.append((f"REGIONAL_VERIFIED_CHANNELS:{reg_key}", seq))

    for attr_name, val in sorted(vars(live_catalog).items()):
        if attr_name.startswith("_") or attr_name in visited_attrs:
            continue
        if isinstance(val, (tuple, list)) and val and isinstance(val[0], live_catalog.LiveChannel):
            channel_containers.append((attr_name, val))
        elif isinstance(val, dict) and val:
            first_v = next(iter(val.values()))
            if isinstance(first_v, (tuple, list)) and first_v and isinstance(first_v[0], live_catalog.LiveChannel):
                for sub_k, seq in val.items():
                    if isinstance(seq, (tuple, list)):
                        channel_containers.append((f"{attr_name}:{sub_k}", seq))

    for _cname, seq in channel_containers:
        within_container_keys: set[str] = set()
        for ch in seq:
            if not isinstance(ch, live_catalog.LiveChannel):
                continue
            ch_key = str(ch.key or "").strip()
            if ch_key not in within_container_keys and ch_key in seen_cross_container_objs:
                # If an aggregate alias tuple repeats the exact same frozen LiveChannel, skip alias copy;
                # if it defines a DIFFERENT LiveChannel with the same key, keep it so audit-static flags duplicate ID!
                if seen_cross_container_objs[ch_key] == ch:
                    continue
            within_container_keys.add(ch_key)
            seen_cross_container_objs.setdefault(ch_key, ch)
            urls = [u for u in (ch.url,) if str(u or "").strip()]
            items.append(
                PoolSourceItem(
                    pool="live",
                    subpool="channels",
                    source_id=ch_key,
                    name=str(ch.name or ch_key).strip(),
                    enabled=True,
                    urls=_dedup_preserve_order(urls),
                    note=str(ch.notes or "").strip(),
                )
            )

    # Built-in playlist mirror sources (GLOBAL_PUBLIC_SOURCES)
    for src in getattr(live_catalog, "GLOBAL_PUBLIC_SOURCES", ()):
        if not isinstance(src, live_catalog.LiveSource):
            continue
        skey = f"playlist:{str(src.key or '').strip()}"
        items.append(
            PoolSourceItem(
                pool="live",
                subpool="playlists",
                source_id=skey,
                name=str(src.name or skey).strip(),
                enabled=True,
                urls=_dedup_preserve_order(src.urls),
                note=str(src.description or "").strip(),
            )
        )

    # Built-in XMLTV EPG guide pool from cozone.core.live_epg
    epg_urls_by_region: dict[str, list[str]] = {}
    default_epg_seen: set[str] = set()
    for reg_key, url in getattr(live_epg, "DEFAULT_EPG_GUIDES", ()):
        rk = str(reg_key or "").strip()
        u = str(url or "").strip()
        if rk in default_epg_seen:
            # Preserve intentional duplicate inside DEFAULT_EPG_GUIDES so audit-static catches it
            items.append(
                PoolSourceItem(
                    pool="live",
                    subpool="epg_guides",
                    source_id=f"epg:{rk}",
                    name=f"EPG ({rk})",
                    enabled=True,
                    urls=(u,) if u else (),
                )
            )
            continue
        default_epg_seen.add(rk)
        epg_urls_by_region.setdefault(rk, []).append(u)

    for reg_key, url in (getattr(live_epg, "REGIONAL_EPG_GUIDES", {}) or {}).items():
        rk = str(reg_key or "").strip()
        u = str(url or "").strip()
        if rk:
            epg_urls_by_region.setdefault(rk, []).append(u)

    for reg_key, mirrors in (getattr(live_epg, "EPG_FALLBACK_MIRRORS", {}) or {}).items():
        rk = str(reg_key or "").strip()
        if rk and isinstance(mirrors, (tuple, list)):
            for u in mirrors:
                if isinstance(u, str) and u.strip():
                    epg_urls_by_region.setdefault(rk, []).append(u.strip())

    for rk, urls in epg_urls_by_region.items():
        items.append(
            PoolSourceItem(
                pool="live",
                subpool="epg_guides",
                source_id=f"epg:{rk}",
                name=f"EPG ({rk})",
                enabled=True,
                urls=_dedup_preserve_order(urls),
            )
        )

    return items


def collect_music_radio_pool() -> list[PoolSourceItem]:
    """3. ``music_radio`` pool from ``free_music_hub`` + optional ``cnhifi_music_provider.BUILTIN_AUDIOPHILE_RADIOS``."""
    from cozone.core import cnhifi_music_provider, free_music_hub, qing_gateway

    items: list[PoolSourceItem] = []

    # 3a. QingGateway bases & free_music_hub API endpoints
    for idx, base in enumerate(getattr(qing_gateway, "BASES", ())):
        b = str(base or "").strip()
        if b:
            items.append(
                PoolSourceItem(
                    pool="music_radio",
                    subpool="music_endpoints",
                    source_id=f"endpoint:qing_gateway_{idx}",
                    name=f"QingGateway ({idx + 1})",
                    enabled=True,
                    urls=(b,),
                )
            )

    for idx, ep in enumerate(getattr(free_music_hub, "_METING_ENDPOINTS", ())):
        u = str(ep or "").strip()
        if u:
            items.append(
                PoolSourceItem(
                    pool="music_radio",
                    subpool="music_endpoints",
                    source_id=f"endpoint:meting_{idx}",
                    name=f"Meting Endpoint ({idx + 1})",
                    enabled=True,
                    urls=(u,),
                )
            )

    single_endpoints = (
        ("endpoint:gdstudio", "GDStudio Music API", getattr(free_music_hub, "_GDSTUDIO_ENDPOINT", "")),
        ("endpoint:qq_smartbox", "QQ Music Smartbox", getattr(free_music_hub, "_QQ_SMARTBOX_ENDPOINT", "")),
        ("endpoint:imeto_search", "i-Meto Meting API", getattr(free_music_hub, "_IMETO_SEARCH_ENDPOINT", "")),
    )
    for sid, label, raw_u in single_endpoints:
        u = str(raw_u or "").strip()
        if u:
            items.append(
                PoolSourceItem(
                    pool="music_radio",
                    subpool="music_endpoints",
                    source_id=sid,
                    name=label,
                    enabled=True,
                    urls=(u,),
                )
            )

    # 3b. Curated podcasts (RSS feeds + backup URLs)
    backup_map: dict[str, tuple[str, ...]] = getattr(free_music_hub, "_PODCAST_BACKUP_URLS", {}) or {}
    podcasts_fn = getattr(free_music_hub, "featured_podcasts", None)
    podcasts = podcasts_fn() if callable(podcasts_fn) else getattr(free_music_hub, "_CURATED_PODCASTS", ())
    for idx, card in enumerate(podcasts or ()):
        cid = str(getattr(card, "card_id", "") or f"podcast_{idx}").strip()
        primary = str(getattr(card, "rss_url", "") or getattr(card, "playlist_url", "") or "").strip()
        backups = backup_map.get(primary, ()) if primary else ()
        urls = _dedup_preserve_order([primary, *backups])
        items.append(
            PoolSourceItem(
                pool="music_radio",
                subpool="podcasts",
                source_id=cid,
                name=str(getattr(card, "title", "") or cid).strip(),
                enabled=True,
                urls=urls,
                note=str(getattr(card, "subtitle", "") or "").strip(),
            )
        )

    # 3c. Curated playlist cards carrying explicit remote HTTP(S) URLs
    for idx, card in enumerate(getattr(free_music_hub, "_CURATED_CARDS", ()) or ()):
        purl = str(getattr(card, "playlist_url", "") or "").strip()
        if not purl:
            continue
        cid = str(getattr(card, "card_id", "") or f"playlist_card_{idx}").strip()
        items.append(
            PoolSourceItem(
                pool="music_radio",
                subpool="playlists_music",
                source_id=cid,
                name=str(getattr(card, "title", "") or cid).strip(),
                enabled=True,
                urls=(purl,),
                note=str(getattr(card, "subtitle", "") or "").strip(),
            )
        )

    # 3d. Dynamic compatibility read for BUILTIN_AUDIOPHILE_RADIOS in cnhifi_music_provider (or free_music_hub)
    seen_radio_containers: set[int] = set()
    for mod in (cnhifi_music_provider, free_music_hub):
        raw_radios = getattr(mod, "BUILTIN_AUDIOPHILE_RADIOS", None)
        if raw_radios is None:
            getter = getattr(mod, "builtin_audiophile_radios", None)
            if callable(getter):
                raw_radios = getter()
        if raw_radios is None or id(raw_radios) in seen_radio_containers:
            continue
        seen_radio_containers.add(id(raw_radios))
        seq: Iterable[Any]
        if isinstance(raw_radios, dict):
            seq = list(raw_radios.items())
        elif isinstance(raw_radios, (list, tuple)):
            seq = raw_radios
        else:
            continue
        for idx, entry in enumerate(seq):
            parsed = _extract_dynamic_source_item(
                entry,
                pool="music_radio",
                subpool="audiophile_radios",
                fallback_prefix="audiophile_radio",
                index=idx,
            )
            if parsed is not None:
                items.append(parsed)

    return items


def collect_ebook_pool() -> list[PoolSourceItem]:
    """4. ``ebook`` pool from ``cozone.core.ebook_hub.EbookHubService().list_sources()``."""
    from cozone.core import ebook_hub

    with tempfile.TemporaryDirectory(prefix="cozone-spg-ebook-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        try:
            svc = ebook_hub.EbookHubService(app_dir_fn=lambda: tmp_path)
        except TypeError:
            svc = ebook_hub.EbookHubService()
        rows = svc.list_sources()

    items: list[PoolSourceItem] = []
    listed_ids: set[str] = set()
    for idx, row in enumerate(rows or ()):
        if isinstance(row, dict):
            sid = str(row.get("source_id") or row.get("id") or f"ebook_{idx}").strip()
            name = str(row.get("name") or row.get("source_name") or sid).strip()
            url = str(row.get("url") or row.get("bookSourceUrl") or "").strip()
            enabled = bool(row.get("enabled", True))
            note = str(row.get("group") or "").strip()
        else:
            parsed = _extract_dynamic_source_item(
                row,
                pool="ebook",
                subpool="ebook",
                fallback_prefix="ebook",
                index=idx,
            )
            if parsed is None:
                continue
            items.append(parsed)
            listed_ids.add(parsed.source_id)
            continue
        listed_ids.add(sid)
        items.append(
            PoolSourceItem(
                pool="ebook",
                subpool="ebook",
                source_id=sid,
                name=name,
                enabled=enabled,
                urls=(url,) if url else (),
                note=note,
            )
        )

    # Also cross-check raw builtin_ebook_sources.json when using the real EbookHubService so raw JSON
    # duplicate source_ids or invalid/private bookSourceUrls are never silently swallowed by _ensure_loaded().
    if getattr(svc, "_explicit_builtin_path", None) is None and hasattr(ebook_hub, "_default_builtin_sources_path"):
        builtin_json = ebook_hub._default_builtin_sources_path()
        if isinstance(builtin_json, Path) and builtin_json.is_file():
            try:
                raw_doc = json.loads(builtin_json.read_text(encoding="utf-8-sig"))
                raw_list = raw_doc.get("sources") if isinstance(raw_doc, dict) else raw_doc
                if isinstance(raw_list, list):
                    raw_seen: set[str] = set()
                    for idx, raw_entry in enumerate(raw_list):
                        if not isinstance(raw_entry, dict):
                            continue
                        rsid = str(raw_entry.get("source_id") or raw_entry.get("id") or "").strip()
                        rurl = str(raw_entry.get("bookSourceUrl") or raw_entry.get("url") or "").strip()
                        rname = str(raw_entry.get("bookSourceName") or raw_entry.get("name") or rsid).strip()
                        renabled = bool(raw_entry.get("enabled", True))
                        if rsid and rsid in raw_seen:
                            items.append(
                                PoolSourceItem(
                                    pool="ebook",
                                    subpool="ebook",
                                    source_id=rsid,
                                    name=rname or rsid,
                                    enabled=renabled,
                                    urls=(rurl,) if rurl else (),
                                )
                            )
                        elif rsid:
                            raw_seen.add(rsid)
                            if rsid not in listed_ids:
                                items.append(
                                    PoolSourceItem(
                                        pool="ebook",
                                        subpool="ebook",
                                        source_id=rsid,
                                        name=rname or rsid,
                                        enabled=renabled,
                                        urls=(rurl,) if rurl else (),
                                    )
                                )
            except (OSError, ValueError):
                pass

    return items


def _split_netdisk_endpoints(endpoint: str, kind: str) -> tuple[str, ...]:
    raw = str(endpoint or "").strip()
    if not raw:
        return ()
    if kind == "pansou_api":
        parts = [u.strip() for u in re.split(r"[\s,;，；\r\n]+", raw) if u.strip()]
        return _dedup_preserve_order(parts)
    return (raw,)


def collect_netdisk_pool() -> list[PoolSourceItem]:
    """5. ``netdisk`` pool from ``default_netdisk_sources()`` + ``curated_netdisk_source_presets()``."""
    from cozone.core import netdisk_search_store

    defaults = list(netdisk_search_store.default_netdisk_sources())
    presets = list(netdisk_search_store.curated_netdisk_source_presets())

    items: list[PoolSourceItem] = []
    seen_from_defaults: set[str] = set()

    def _is_excluded_local_template(src: Any) -> bool:
        sid = str(getattr(src, "id", "") or "").strip()
        enabled = bool(getattr(src, "enabled", False))
        if enabled:
            # Never exclude a default-enabled source: if it points to 127.0.0.1, SSRF gate MUST catch it!
            return False
        if sid in _LOCAL_NETDISK_TEMPLATE_IDS:
            return True
        kind = str(getattr(src, "kind", "") or "").strip()
        label_hay = f"{getattr(src, 'name', '')} {getattr(src, 'note', '')}"
        return (
            kind in ("pansou_api", "custom_json")
            and "local" in sid.lower()
            and any(tok in label_hay for tok in ("自建", "本机", "本地", "局域网"))
        )

    for idx, src in enumerate(defaults):
        if _is_excluded_local_template(src):
            continue
        sid = str(getattr(src, "id", "") or f"netdisk_{idx}").strip()
        kind = str(getattr(src, "kind", "") or "").strip()
        seen_from_defaults.add(sid)
        items.append(
            PoolSourceItem(
                pool="netdisk",
                subpool="netdisk",
                source_id=sid,
                name=str(getattr(src, "name", "") or sid).strip(),
                enabled=bool(getattr(src, "enabled", True)),
                urls=_split_netdisk_endpoints(str(getattr(src, "endpoint", "") or ""), kind),
                note=str(getattr(src, "note", "") or "").strip(),
            )
        )

    seen_in_presets: set[str] = set()
    for idx, src in enumerate(presets):
        if _is_excluded_local_template(src):
            continue
        sid = str(getattr(src, "id", "") or f"netdisk_preset_{idx}").strip()
        kind = str(getattr(src, "kind", "") or "").strip()
        if sid in seen_from_defaults and sid not in seen_in_presets:
            # Cross-list deduplication between default_netdisk_sources() and curated_netdisk_source_presets()
            seen_in_presets.add(sid)
            continue
        seen_in_presets.add(sid)
        items.append(
            PoolSourceItem(
                pool="netdisk",
                subpool="netdisk",
                source_id=sid,
                name=str(getattr(src, "name", "") or sid).strip(),
                enabled=bool(getattr(src, "enabled", True)),
                urls=_split_netdisk_endpoints(str(getattr(src, "endpoint", "") or ""), kind),
                note=str(getattr(src, "note", "") or "").strip(),
            )
        )

    return items


def _discover_online_comic_sources() -> list[PoolSourceItem]:
    """Dynamically discover online comic sources from ``comic_open_sources``, ``comic_section``, and core providers."""
    discovered: list[PoolSourceItem] = []
    seen_canonical_ids: set[str] = set()

    def _canonical_comic_id(raw_id: str) -> str:
        low = str(raw_id or "").strip().lower()
        if low == "online":
            return "mangadex"
        return low

    def _ingest_from_sequence(seq: Iterable[Any], *, allow_within_dups: bool) -> None:
        local_seen: set[str] = set()
        for idx, raw in enumerate(seq):
            parsed = _extract_dynamic_source_item(
                raw,
                pool="portal_media",
                subpool="comic",
                fallback_prefix="comic",
                index=idx,
                sensitive_surface=False,
            )
            if parsed is None:
                continue
            cid = _canonical_comic_id(parsed.source_id)
            if cid in _NON_ONLINE_COMIC_KEYS:
                continue
            if not parsed.urls:
                continue
            if cid in local_seen:
                if allow_within_dups:
                    discovered.append(
                        PoolSourceItem(
                            pool="portal_media",
                            subpool="comic",
                            source_id=f"comic:{cid}",
                            name=parsed.name,
                            enabled=parsed.enabled,
                            urls=parsed.urls,
                            note=parsed.note,
                        )
                    )
                continue
            local_seen.add(cid)
            if cid in seen_canonical_ids:
                continue
            seen_canonical_ids.add(cid)
            discovered.append(
                PoolSourceItem(
                    pool="portal_media",
                    subpool="comic",
                    source_id=f"comic:{cid}",
                    name=parsed.name,
                    enabled=parsed.enabled,
                    urls=parsed.urls,
                    note=parsed.note,
                )
            )

    def _scan_comic_module(mod: Any) -> None:
        for fn_name in (
            "default_comic_sources",
            "builtin_comic_sources",
            "open_comic_sources",
            "online_comic_sources",
            "list_comic_sources",
            "all_comic_sources",
            "create_open_comic_sources",
            "build_open_comic_sources",
            "get_open_comic_sources",
            "comic_sources",
        ):
            fn = getattr(mod, fn_name, None)
            if callable(fn):
                try:
                    res = fn()
                except TypeError:
                    continue
                if isinstance(res, dict):
                    _ingest_from_sequence(list(res.items()), allow_within_dups=True)
                    return
                if isinstance(res, (list, tuple)):
                    _ingest_from_sequence(res, allow_within_dups=True)
                    return

        for attr_name in (
            "BUILTIN_COMIC_SOURCES",
            "OPEN_COMIC_SOURCES",
            "ONLINE_COMIC_SOURCES",
            "DEFAULT_COMIC_SOURCES",
            "COMIC_OPEN_SOURCES",
            "COMIC_SOURCES",
            "SOURCES",
            "PROVIDERS",
            "SITES",
        ):
            val = getattr(mod, attr_name, None)
            if isinstance(val, dict) and val:
                _ingest_from_sequence(list(val.items()), allow_within_dups=True)
            elif isinstance(val, (list, tuple)) and val:
                _ingest_from_sequence(val, allow_within_dups=True)

        # Also inspect Source/Provider classes defined in the module if not yet registered
        cls_candidates = []
        for attr_name, val in sorted(vars(mod).items()):
            if attr_name.startswith("_") or not isinstance(val, type):
                continue
            if getattr(val, "__module__", "") != getattr(mod, "__name__", ""):
                continue
            if attr_name.endswith(("Source", "Provider", "Adapter")) and attr_name != "LocalSource":
                cls_candidates.append(val)
        if cls_candidates:
            _ingest_from_sequence(cls_candidates, allow_within_dups=False)

    # 1. Primary expansion module: cozone.core.comic_open_sources (if present)
    try:
        open_mod = importlib.import_module("cozone.core.comic_open_sources")
    except ImportError:
        open_mod = None
    if open_mod is not None:
        _scan_comic_module(open_mod)

    # 2. Baseline built-in online comic modules: MangaDex + WEBTOON
    from cozone.core import comic_mangadex, comic_webtoon

    baseline_comics = [
        {
            "id": "webtoon",
            "name": "WEBTOON",
            "urls": [getattr(comic_webtoon, "ROOT", ""), getattr(comic_webtoon, "SITE", "")],
            "enabled": True,
        },
        {
            "id": "mangadex",
            "name": "MangaDex",
            "urls": [getattr(comic_mangadex, "API", ""), getattr(comic_mangadex, "SITE", "")],
            "enabled": True,
        },
    ]
    _ingest_from_sequence(baseline_comics, allow_within_dups=False)

    # 3. Inspect cozone.gui.studio.comic_section (AST imports of cozone.core.comic_* + runtime source tables)
    comic_sec_path = REPO_ROOT / "cozone" / "gui" / "studio" / "comic_section.py"
    referenced_core_mods: list[str] = []
    if comic_sec_path.is_file():
        try:
            tree = ast.parse(comic_sec_path.read_text(encoding="utf-8-sig"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module:
                    mod_tail = node.module.split(".")[-1]
                    if (
                        mod_tail.startswith("comic_")
                        and mod_tail not in _IGNORED_COMIC_CORE_MODULES
                        and mod_tail not in ("comic_mangadex", "comic_webtoon", "comic_open_sources", "comic_reader")
                    ):
                        referenced_core_mods.append(f"cozone.core.{mod_tail}")
        except (OSError, SyntaxError):
            pass

    for mod_name in dict.fromkeys(referenced_core_mods):
        try:
            extra_mod = importlib.import_module(mod_name)
        except ImportError:
            continue
        _scan_comic_module(extra_mod)
        # Module-level SITE/API/ROOT fallback for single-site modules like comic_mangadex/comic_webtoon
        short_key = mod_name.rsplit(".", 1)[-1].removeprefix("comic_")
        mod_urls = [
            str(getattr(extra_mod, a, "") or "").strip()
            for a in ("API", "ROOT", "SITE", "BASE_URL")
            if str(getattr(extra_mod, a, "") or "").strip()
        ]
        if short_key and mod_urls:
            _ingest_from_sequence(
                [{"id": short_key, "name": short_key, "urls": mod_urls, "enabled": True}],
                allow_within_dups=False,
            )

    try:
        comic_sec_mod = importlib.import_module("cozone.gui.studio.comic_section")
    except Exception:
        comic_sec_mod = None
    if comic_sec_mod is not None:
        _scan_comic_module(comic_sec_mod)

    return discovered


def collect_portal_media_pool() -> list[PoolSourceItem]:
    """6. ``portal_media`` pool (non-archived ``vhub_registry`` sources + online ``comic`` sources)."""
    from cozone.core import settings as _settings, vhub_registry

    items: list[PoolSourceItem] = []

    with tempfile.TemporaryDirectory(prefix="cozone-spg-pm-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        orig_app_dir = _settings.app_dir
        orig_vr_app_dir = getattr(vhub_registry, "app_dir", None)
        try:
            _settings.app_dir = lambda: tmp_path
            if orig_vr_app_dir is not None:
                vhub_registry.app_dir = lambda: tmp_path
            vhub_entries = vhub_registry.all_manageable_sources()
        finally:
            _settings.app_dir = orig_app_dir
            if orig_vr_app_dir is not None:
                vhub_registry.app_dir = orig_vr_app_dir

    get_adapter = getattr(vhub_registry, "get_adapter", None)
    for idx, entry in enumerate(vhub_entries or ()):
        kind = str(getattr(entry, "kind", "") or "").strip()
        if kind == "archived_legacy":
            continue
        key = str(getattr(entry, "key", "") or f"pm_video_{idx}").strip()
        urls_list: list[str] = []
        entry_url = str(getattr(entry, "entry_url", "") or "").strip()
        if entry_url:
            urls_list.append(entry_url)
        if callable(get_adapter):
            adapter = get_adapter(key)
            if adapter is not None:
                for m in getattr(adapter, "mirrors", ()) or ():
                    if isinstance(m, str) and m.strip():
                        urls_list.append(m.strip())
                ab = str(getattr(adapter, "active_base", "") or "").strip()
                if ab:
                    urls_list.append(ab)
        items.append(
            PoolSourceItem(
                pool="portal_media",
                subpool="portal_video",
                source_id=key,
                name=str(getattr(entry, "title", "") or key).strip(),
                enabled=bool(getattr(entry, "enabled", True)),
                urls=_dedup_preserve_order(urls_list),
                note=str(getattr(entry, "reason", "") or "").strip(),
                sensitive_surface=True,
            )
        )

    items.extend(_discover_online_comic_sources())
    return items


def collect_all_source_pools() -> dict[str, list[PoolSourceItem]]:
    """Collect all six built-in resource pools in canonical order."""
    return {
        "cinema": collect_cinema_pool(),
        "live": collect_live_pool(),
        "music_radio": collect_music_radio_pool(),
        "ebook": collect_ebook_pool(),
        "netdisk": collect_netdisk_pool(),
        "portal_media": collect_portal_media_pool(),
    }


def parse_min_counts(specs: str | Sequence[str] | None) -> dict[str, int]:
    """Parse ``--min-counts cinema=50,ebook=85,netdisk=28,live=260,vhub=60,comic=8`` into canonical keys."""
    if specs is None:
        return {}
    raw_chunks = [specs] if isinstance(specs, str) else list(specs)
    parsed: dict[str, int] = {}
    for chunk in raw_chunks:
        for token in str(chunk or "").split(","):
            part = token.strip()
            if not part:
                continue
            if "=" not in part:
                raise SourcePoolGateError(f"--min-counts 格式无效（应为 key=整数）: {part!r}")
            raw_k, raw_v = part.split("=", 1)
            k = raw_k.strip().lower()
            if k not in _MIN_COUNT_KEY_ALIASES:
                raise SourcePoolGateError(
                    f"--min-counts 包含未知资源池键名 {raw_k!r}（支持: {sorted(_MIN_COUNT_KEY_ALIASES)}）"
                )
            try:
                threshold = int(raw_v.strip())
            except ValueError as exc:
                raise SourcePoolGateError(f"--min-counts 阈值必须为整数: {part!r}") from exc
            if threshold < 0:
                raise SourcePoolGateError(f"--min-counts 阈值不能为负数: {part!r}")
            canonical = _MIN_COUNT_KEY_ALIASES[k]
            parsed[canonical] = max(parsed.get(canonical, 0), threshold)
    return parsed


def _compute_canonical_counts(pools: dict[str, list[PoolSourceItem]]) -> dict[str, int]:
    pm_items = pools.get("portal_media", [])
    live_items = pools.get("live", [])
    return {
        "cinema": len(pools.get("cinema", [])),
        "live": len(live_items),
        "live_channels": sum(1 for x in live_items if x.subpool == "channels"),
        "live_playlists": sum(1 for x in live_items if x.subpool == "playlists"),
        "live_epg": sum(1 for x in live_items if x.subpool == "epg_guides"),
        "music_radio": len(pools.get("music_radio", [])),
        "ebook": len(pools.get("ebook", [])),
        "netdisk": len(pools.get("netdisk", [])),
        "portal_media": len(pm_items),
        "portal_video": sum(1 for x in pm_items if x.subpool == "portal_video"),
        "comic": sum(1 for x in pm_items if x.subpool == "comic"),
    }


def audit_static(
    pools: dict[str, list[PoolSourceItem]] | None = None,
    *,
    min_counts: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Run offline static audit across all six resource pools.

    Verifies:
    - Zero duplicate IDs within each pool
    - Every enabled remote URL (and any non-empty disabled non-template URL) is valid ``http/https``
      with zero private/loopback/link-local SSRF targets
    - Zero ``FORBIDDEN_DISCLOSURE_RE`` matches across all source metadata and URLs
    - Optional ``min_counts`` thresholds (e.g. ``cinema=50,ebook=85,netdisk=28,live=260,vhub=60,comic=8``)
    """
    active_pools = pools if pools is not None else collect_all_source_pools()
    thresholds = dict(min_counts or {})

    pool_reports: dict[str, dict[str, Any]] = {}
    violations: list[str] = []
    total_sources = 0
    total_enabled = 0
    total_checked_urls = 0
    total_disclosure_hits = 0

    for pool_name in POOL_NAMES:
        entries = list(active_pools.get(pool_name, []))
        seen_ids: set[str] = set()
        dup_ids: list[str] = []
        invalid_urls: list[dict[str, str]] = []
        ssrf_violations: list[dict[str, str]] = []
        forbidden_disclosures: list[dict[str, str]] = []
        subpool_counts: dict[str, int] = {}
        checked_urls = 0
        enabled_cnt = 0

        for item in entries:
            total_sources += 1
            if item.enabled:
                enabled_cnt += 1
                total_enabled += 1
            subpool_counts[item.subpool] = subpool_counts.get(item.subpool, 0) + 1
            pub_id = item.public_id()

            raw_id = str(item.source_id or "").strip()
            if not raw_id:
                invalid_urls.append({"id": pub_id or "<empty>", "reason": "源 ID 为空"})
                violations.append(f"{pool_name}: 存在空 source_id 条目")
            elif raw_id in seen_ids:
                if pub_id not in dup_ids:
                    dup_ids.append(pub_id)
                violations.append(f"{pool_name}: 检测到重复源 ID ({pub_id})")
            else:
                seen_ids.add(raw_id)

            # Forbidden disclosure scan across id / name / note / urls (never echo the raw matched term!)
            fields_to_scan: list[tuple[str, str]] = [
                ("id", item.source_id),
                ("name", item.name),
                ("note", item.note),
            ]
            for u_idx, u_val in enumerate(item.urls):
                fields_to_scan.append((f"url[{u_idx}]", u_val))

            for field_name, field_val in fields_to_scan:
                hits = FORBIDDEN_DISCLOSURE_RE.findall(str(field_val or ""))
                if hits:
                    total_disclosure_hits += len(hits)
                    forbidden_disclosures.append(
                        {
                            "id": pub_id,
                            "field": field_name,
                            "hits": str(len(hits)),
                            "reason": "命中禁止披露词规则 [已脱敏拦截]",
                        }
                    )
                    violations.append(f"{pool_name}: 源 {pub_id} 字段 {field_name} 命中禁止披露词 ({len(hits)} 处)")

            # Remote URL & SSRF validation
            if item.enabled and not item.urls:
                invalid_urls.append({"id": pub_id, "reason": "默认启用源缺少远端 URL"})
                violations.append(f"{pool_name}: 默认启用源 {pub_id} 缺少远端 URL")
            for u_val in item.urls:
                if not item.enabled and not str(u_val or "").strip():
                    continue
                checked_urls += 1
                total_checked_urls += 1
                ok_url, kind, reason = validate_static_remote_url(u_val)
                if not ok_url:
                    rec = {"id": pub_id, "reason": _sanitize_public_text(reason)}
                    if kind == "ssrf":
                        ssrf_violations.append(rec)
                        violations.append(f"{pool_name}: 源 {pub_id} 命中私网/回环 SSRF 拦截 ({rec['reason']})")
                    else:
                        invalid_urls.append(rec)
                        violations.append(f"{pool_name}: 源 {pub_id} URL 非法 ({rec['reason']})")

        if not entries:
            violations.append(f"{pool_name}: 资源池为空 (0 条目)")

        pool_reports[pool_name] = {
            "pool": pool_name,
            "total": len(entries),
            "enabled": enabled_cnt,
            "disabled": len(entries) - enabled_cnt,
            "checked_urls": checked_urls,
            "subpools": subpool_counts,
            "duplicate_ids": dup_ids,
            "invalid_urls": invalid_urls,
            "ssrf_violations": ssrf_violations,
            "forbidden_disclosure_hits": len(forbidden_disclosures),
            "forbidden_disclosures": forbidden_disclosures,
        }

    counts = _compute_canonical_counts(active_pools)
    threshold_failures: list[dict[str, Any]] = []
    for key, req_min in sorted(thresholds.items()):
        actual = counts.get(key, 0)
        if actual < req_min:
            threshold_failures.append({"key": key, "actual": actual, "required": req_min})
            violations.append(f"资源池数量未达阈值 {key}: 实际={actual}, 要求>={req_min}")

    return {
        "ok": len(violations) == 0,
        "mode": "audit-static",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "total_sources": total_sources,
        "total_enabled": total_enabled,
        "total_checked_urls": total_checked_urls,
        "forbidden_disclosure_hits": total_disclosure_hits,
        "counts": counts,
        "min_counts_required": thresholds,
        "threshold_failures": threshold_failures,
        "pools": pool_reports,
        "violations": violations,
    }


def _percentile(sorted_vals: Sequence[float], pct: float) -> float | None:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return round(float(sorted_vals[0]), 2)
    rank = (max(0.0, min(100.0, float(pct))) / 100.0) * (len(sorted_vals) - 1)
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    if lo == hi:
        return round(float(sorted_vals[lo]), 2)
    weight = rank - lo
    val = float(sorted_vals[lo]) * (1.0 - weight) + float(sorted_vals[hi]) * weight
    return round(val, 2)


class _NoAutoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _build_ssl_context() -> ssl.SSLContext:
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


def _default_http_probe(item: PoolSourceItem, raw_url: str, timeout: float) -> tuple[bool, float, int, str]:
    """Perform a single SSRF-guarded bounded HTTP(S) GET probe (max 4 KiB, max 3 hops)."""
    from cozone.core.live_catalog import PublicHTTPURLError, validate_public_http_url

    prepared, prep_err = _prepare_url_for_parse(raw_url, for_probe=True)
    if prepared is None:
        return False, 0.0, 0, prep_err

    ok_static, _kind, reason = validate_static_remote_url(prepared)
    if not ok_static:
        return False, 0.0, 0, reason

    deadline = time.monotonic() + max(0.2, float(timeout))
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=_build_ssl_context()),
        _NoAutoRedirect(),
    )

    current_url = prepared
    t0 = time.monotonic()
    for _hop in range(_MAX_PROBE_REDIRECTS + 1):
        rem = deadline - time.monotonic()
        if rem <= 0.05:
            return False, round((time.monotonic() - t0) * 1000.0, 2), 0, "timeout"
        try:
            validate_public_http_url(current_url, resolve_dns=True, deadline=deadline)
        except PublicHTTPURLError as exc:
            return False, round((time.monotonic() - t0) * 1000.0, 2), 0, _sanitize_public_text(str(exc))

        rem = deadline - time.monotonic()
        if rem <= 0.05:
            return False, round((time.monotonic() - t0) * 1000.0, 2), 0, "timeout"

        parsed = urlsplit(current_url)
        clean_url = urlunsplit((parsed.scheme, parsed.netloc, parsed.path or "/", parsed.query, ""))
        req = urllib.request.Request(
            clean_url,
            method="GET",
            headers={
                "User-Agent": _PROBE_UA,
                "Accept": "*/*",
                "Range": f"bytes=0-{_MAX_PROBE_BYTES - 1}",
                "Connection": "close",
            },
        )
        try:
            resp = opener.open(req, timeout=max(0.1, rem))
            try:
                status = int(getattr(resp, "status", 0) or resp.getcode() or 0)
                _ = resp.read(_MAX_PROBE_BYTES)
            finally:
                resp.close()
            elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
            ok = 200 <= status < 400
            return ok, elapsed_ms, status, f"HTTP {status}"
        except urllib.error.HTTPError as exc:
            status = int(getattr(exc, "code", 0) or 0)
            headers = getattr(exc, "headers", None)
            try:
                exc.close()
            except Exception:
                pass
            if status in (301, 302, 303, 307, 308) and headers is not None:
                loc = headers.get("Location")
                if loc:
                    current_url = urljoin(clean_url, loc.strip())
                    ok_redir, _rk, r_reason = validate_static_remote_url(current_url)
                    if not ok_redir:
                        return False, round((time.monotonic() - t0) * 1000.0, 2), status, r_reason
                    continue
            elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
            return False, elapsed_ms, status, f"HTTP {status}"
        except Exception as exc:
            elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
            return False, elapsed_ms, 0, _sanitize_public_text(type(exc).__name__)

    return False, round((time.monotonic() - t0) * 1000.0, 2), 0, "too_many_redirects"


def _probe_single_item(
    item: PoolSourceItem,
    *,
    timeout: float,
    probe_fn: Callable[[PoolSourceItem, str, float], tuple[bool, float, int, str]],
) -> ProbeOutcome:
    pub_id = item.public_id()
    if not item.urls:
        return ProbeOutcome(
            pool=item.pool,
            subpool=item.subpool,
            public_id=pub_id,
            ok=False,
            latency_ms=None,
            elapsed_ms=0.0,
            status_code=0,
            detail="missing_url",
        )

    t_start = time.monotonic()
    deadline = t_start + max(0.1, float(timeout))
    last_status = 0
    last_detail = "probe_failed"
    last_elapsed = 0.0

    for candidate_url in item.urls:
        ok_static, _kind, reason = validate_static_remote_url(candidate_url)
        if not ok_static:
            last_detail = _sanitize_public_text(reason)
            continue
        rem = deadline - time.monotonic()
        if rem <= 0.02:
            last_detail = "timeout"
            break
        try:
            ok, lat_ms, status, detail = probe_fn(item, candidate_url, rem)
        except Exception as exc:
            ok = False
            lat_ms = round((time.monotonic() - t_start) * 1000.0, 2)
            status = 0
            detail = type(exc).__name__
        last_elapsed = max(0.0, float(lat_ms))
        last_status = int(status or 0)
        last_detail = _sanitize_public_text(detail)
        if ok:
            return ProbeOutcome(
                pool=item.pool,
                subpool=item.subpool,
                public_id=pub_id,
                ok=True,
                latency_ms=round(last_elapsed, 2),
                elapsed_ms=round(last_elapsed, 2),
                status_code=last_status,
                detail=last_detail or "ok",
            )

    total_elapsed = last_elapsed or round((time.monotonic() - t_start) * 1000.0, 2)
    return ProbeOutcome(
        pool=item.pool,
        subpool=item.subpool,
        public_id=pub_id,
        ok=False,
        latency_ms=None,
        elapsed_ms=round(total_elapsed, 2),
        status_code=last_status,
        detail=last_detail,
    )


def _summarize_outcomes(outcomes: Sequence[ProbeOutcome]) -> dict[str, Any]:
    probed = len(outcomes)
    ok_latencies = sorted(
        float(o.latency_ms) for o in outcomes if o.ok and o.latency_ms is not None and math.isfinite(o.latency_ms)
    )
    ok_cnt = sum(1 for o in outcomes if o.ok)
    fail_cnt = probed - ok_cnt
    rate = round(ok_cnt / probed, 4) if probed > 0 else 0.0
    return {
        "probed": probed,
        "ok": ok_cnt,
        "failed": fail_cnt,
        "response_rate": rate,
        "p50_ms": _percentile(ok_latencies, 50.0),
        "p90_ms": _percentile(ok_latencies, 90.0),
        "min_ms": round(ok_latencies[0], 2) if ok_latencies else None,
        "max_ms": round(ok_latencies[-1], 2) if ok_latencies else None,
    }


def probe_live(
    pools: dict[str, list[PoolSourceItem]] | None = None,
    *,
    workers: int = 24,
    timeout: float = 3.0,
    probe_fn: Callable[[PoolSourceItem, str, float], tuple[bool, float, int, str]] | None = None,
    limit_per_pool: int = 0,
    min_response_rate: float = 0.0,
) -> dict[str, Any]:
    """Probe enabled built-in sources concurrently across 24 worker threads and compute P50/P90 & response rates."""
    if int(workers) < 1:
        raise SourcePoolGateError(f"--workers 必须 >= 1: {workers!r}")
    if not math.isfinite(float(timeout)) or float(timeout) <= 0.0:
        raise SourcePoolGateError(f"--timeout 必须 > 0: {timeout!r}")

    active_pools = pools if pools is not None else collect_all_source_pools()
    eff_workers = max(1, min(int(workers), 64))
    eff_timeout = float(timeout)
    runner = probe_fn if probe_fn is not None else _default_http_probe

    tasks: list[tuple[int, PoolSourceItem]] = []
    for pool_name in POOL_NAMES:
        enabled_items = [it for it in active_pools.get(pool_name, []) if it.enabled]
        if int(limit_per_pool or 0) > 0:
            enabled_items = enabled_items[: int(limit_per_pool)]
        for it in enabled_items:
            tasks.append((len(tasks), it))

    ordered_outcomes: dict[int, ProbeOutcome] = {}
    t0 = time.monotonic()
    if tasks:
        with ThreadPoolExecutor(max_workers=min(eff_workers, len(tasks)), thread_name_prefix="cz-pool-probe") as ex:
            fut_map = {
                ex.submit(_probe_single_item, item, timeout=eff_timeout, probe_fn=runner): idx
                for idx, item in tasks
            }
            for fut in as_completed(fut_map):
                idx = fut_map[fut]
                ordered_outcomes[idx] = fut.result()
    wall_ms = round((time.monotonic() - t0) * 1000.0, 2)

    all_outcomes = [ordered_outcomes[i] for i in range(len(tasks))]
    by_pool: dict[str, list[ProbeOutcome]] = {p: [] for p in POOL_NAMES}
    for out in all_outcomes:
        by_pool.setdefault(out.pool, []).append(out)

    pool_summaries: dict[str, dict[str, Any]] = {}
    for pool_name in POOL_NAMES:
        p_outs = by_pool.get(pool_name, [])
        summary = _summarize_outcomes(p_outs)
        sub_groups: dict[str, list[ProbeOutcome]] = {}
        for o in p_outs:
            sub_groups.setdefault(o.subpool, []).append(o)
        summary["pool"] = pool_name
        summary["subpools"] = {sk: _summarize_outcomes(sv) for sk, sv in sub_groups.items()}
        summary["items"] = [
            {
                "id": o.public_id,
                "subpool": o.subpool,
                "ok": o.ok,
                "latency_ms": o.latency_ms,
                "status_code": o.status_code,
                "detail": o.detail,
            }
            for o in p_outs
        ]
        pool_summaries[pool_name] = summary

    overall = _summarize_outcomes(all_outcomes)
    min_rate = max(0.0, min(1.0, float(min_response_rate or 0.0)))
    gate_ok = bool(overall["response_rate"] >= min_rate) if overall["probed"] > 0 else (min_rate <= 0.0)

    return {
        "ok": gate_ok,
        "mode": "probe-live",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "workers": eff_workers,
        "timeout_s": eff_timeout,
        "wall_time_ms": wall_ms,
        "min_response_rate_required": min_rate,
        "overall": overall,
        "pools": pool_summaries,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="COZONE six-pool static compliance gate and 24-worker live health prober"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_static = sub.add_parser("audit-static", help="Offline static ID/HTTP(S)/SSRF/disclosure/min-count gate")
    p_static.add_argument("--out", type=Path, default=None, help="Output JSON audit report path")
    p_static.add_argument(
        "--min-counts",
        action="append",
        dest="min_counts",
        default=None,
        help="Comma-separated minimum counts, e.g. cinema=50,ebook=85,netdisk=28,live=260,vhub=60,comic=8",
    )

    p_live = sub.add_parser("probe-live", help="Concurrent live reachability and P50/P90 latency probe")
    p_live.add_argument("--workers", type=int, default=24, help="Concurrent worker threads (default: 24)")
    p_live.add_argument("--timeout", type=float, default=3.0, help="Per-source timeout in seconds (default: 3.0)")
    p_live.add_argument("--out", type=Path, default=None, help="Output JSON probe report path")
    p_live.add_argument("--limit-per-pool", type=int, default=0, help="Optional max enabled items probed per pool")
    p_live.add_argument(
        "--min-response-rate",
        type=float,
        default=0.0,
        help="Optional overall response rate floor in [0.0, 1.0]",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    out_path: Path | None = getattr(args, "out", None)

    try:
        if args.cmd == "audit-static":
            thresholds = parse_min_counts(args.min_counts)
            report = audit_static(min_counts=thresholds)
        elif args.cmd == "probe-live":
            report = probe_live(
                workers=args.workers,
                timeout=args.timeout,
                limit_per_pool=args.limit_per_pool,
                min_response_rate=args.min_response_rate,
            )
        else:
            raise SourcePoolGateError(f"未知子命令: {args.cmd}")
    except SourcePoolGateError as exc:
        err_payload = {
            "ok": False,
            "mode": str(args.cmd),
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "error": _sanitize_public_text(str(exc)),
        }
        if out_path is not None:
            write_json_report(out_path, err_payload)
        print(f"SOURCE_POOL_GATE_ERROR: {err_payload['error']}", file=sys.stderr)
        return 1

    if out_path is not None:
        write_json_report(out_path, report)

    # Print concise, 100% neutral summary to stdout (never dumping raw URLs or sensitive titles)
    if args.cmd == "audit-static":
        summary_out = {
            "ok": report["ok"],
            "mode": report["mode"],
            "total_sources": report["total_sources"],
            "total_enabled": report["total_enabled"],
            "counts": report["counts"],
            "forbidden_disclosure_hits": report["forbidden_disclosure_hits"],
            "violations_count": len(report["violations"]),
        }
    else:
        summary_out = {
            "ok": report["ok"],
            "mode": report["mode"],
            "workers": report["workers"],
            "timeout_s": report["timeout_s"],
            "overall": report["overall"],
            "pools": {
                k: {
                    "probed": v["probed"],
                    "ok": v["ok"],
                    "response_rate": v["response_rate"],
                    "p50_ms": v["p50_ms"],
                    "p90_ms": v["p90_ms"],
                }
                for k, v in report["pools"].items()
            },
        }
    print(json.dumps(summary_out, ensure_ascii=False))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
