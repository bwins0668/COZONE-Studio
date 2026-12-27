"""Persistent local storage for user-imported custom M3U & inline-channel live subscriptions."""
from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import errno
import hashlib
import ipaddress
import json
import math
import os
from pathlib import Path
import socket
import tempfile
import threading
import time
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from .live_catalog import (
    LiveChannel,
    LiveSource,
    PublicHTTPURLError,
    _channel_key,
    _classify_stream_source,
    normalize_region_name,
    validate_public_http_url,
)

MAX_CUSTOM_SOURCES = 64
MAX_INLINE_CHANNELS_PER_SOURCE = 2000
MAX_BACKUP_URLS_PER_CHANNEL = 12
MAX_CUSTOM_SOURCES_FILE_BYTES = 16 * 1024 * 1024
_ALLOWED_SOURCE_TYPES: frozenset[str] = frozenset({"hls", "stream", "youtube_live"})


def _clean_text(value: Any, limit: int) -> str:
    if isinstance(value, str):
        text = value
    elif isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        text = str(value)
    else:
        return ""
    return " ".join(text.replace("\xa0", " ").split())[:limit]


def _normalize_timestamp(value: Any, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(num) or num < 0.0:
        return default
    if num >= 1e11:
        return num / 1000.0
    return num


def _assert_public_numeric_host(host: str) -> None:
    canonical = str(host or "").rstrip(".").lower()
    if not canonical:
        raise PublicHTTPURLError("URL 不是公开地址")
    try:
        packed = socket.inet_aton(canonical)
    except OSError:
        return
    addr = ipaddress.IPv4Address(packed)
    if (
        not addr.is_global
        or addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_reserved
        or addr.is_multicast
        or addr.is_unspecified
    ):
        raise PublicHTTPURLError("URL 不是公开地址")


def _validate_public_url(value: Any) -> str:
    if not isinstance(value, str):
        raise PublicHTTPURLError("请输入有效的 HTTP(S) 地址")
    clean = validate_public_http_url(value, resolve_dns=False)
    parsed = urlsplit(clean)
    _assert_public_numeric_host(parsed.hostname or "")
    return clean


def _sanitize_public_url(value: Any) -> str:
    try:
        return _validate_public_url(value)
    except PublicHTTPURLError:
        return ""


def _sanitize_public_image_url(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    cur = value.strip()
    if not cur:
        return ""
    for _ in range(3):
        parsed = urlsplit(cur)
        is_proxy = parsed.path.lower() == "/api/proxy/image" and (
            not parsed.scheme or parsed.scheme.lower() in {"http", "https"}
        )
        if not is_proxy:
            break
        inner = ""
        for k, v in parse_qsl(parsed.query, keep_blank_values=False):
            if k == "u" and v.strip():
                inner = v.strip()
                break
        if not inner:
            return ""
        cur = inner
    return _sanitize_public_url(cur)


def _url_dedup_key(url: str) -> tuple[str, str, int, str, str]:
    parsed = urlsplit(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower().rstrip(".")
    port = parsed.port or (443 if scheme == "https" else 80)
    return (scheme, host, port, parsed.path, parsed.query)


def _sanitize_source_key(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    text = raw.strip()
    if not text or len(text) > 128:
        return ""
    if "://" in text or "/" in text or "\\" in text or ".." in text:
        return ""
    if any(ord(ch) <= 32 or ord(ch) == 127 for ch in text):
        return ""
    return text


def _sanitize_channel_key(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    text = raw.strip()
    if not text or len(text) > 256:
        return ""
    if "://" in text or any(ord(ch) <= 32 or ord(ch) == 127 for ch in text):
        return ""
    return text


def _clone_channel_dict(ch: dict[str, Any]) -> dict[str, Any]:
    copied = dict(ch)
    if "backup_urls" in copied and isinstance(copied["backup_urls"], (list, tuple)):
        copied["backup_urls"] = list(copied["backup_urls"])
    return copied


def sanitize_inline_channel(raw: Any) -> dict[str, Any] | None:
    """Validate and sanitize a single inline custom live channel dictionary.

    Enforces public HTTP/HTTPS URL sanitization (rejecting ``file://``,
    loopback/private/link-local/obfuscated numeric IPs, embedded credentials,
    and malformed entries) and retains only allowlisted metadata fields.
    """
    if not isinstance(raw, dict):
        return None
    clean_url = _sanitize_public_url(raw.get("url"))
    if not clean_url:
        return None

    name = _clean_text(raw.get("name"), 160) or _clean_text(raw.get("title"), 160) or "未命名频道"
    group = (
        _clean_text(raw.get("group"), 128)
        or _clean_text(raw.get("group_title"), 128)
        or _clean_text(raw.get("group-title"), 128)
    )
    raw_category = _clean_text(raw.get("category"), 64)
    category = raw_category or (group.split(";")[0].strip()[:64] if group else "") or "自定义"
    logo = (
        _sanitize_public_image_url(raw.get("logo"))
        or _sanitize_public_image_url(raw.get("tvg_logo"))
        or _sanitize_public_image_url(raw.get("tvg-logo"))
        or _sanitize_public_image_url(raw.get("icon"))
    )
    tvg_id = (
        _clean_text(raw.get("tvg_id"), 128)
        or _clean_text(raw.get("tvg-id"), 128)
        or _clean_text(raw.get("tvgId"), 128)
    )
    raw_country = (
        _clean_text(raw.get("country"), 64)
        or _clean_text(raw.get("region"), 64)
        or _clean_text(raw.get("tvg_country"), 64)
        or _clean_text(raw.get("tvg-country"), 64)
    )
    country = "" if (not raw_country or raw_country.casefold() == "custom") else normalize_region_name(raw_country)
    language = (
        _clean_text(raw.get("language"), 64)
        or _clean_text(raw.get("tvg_language"), 64)
        or _clean_text(raw.get("tvg-language"), 64)
    )
    key = _sanitize_channel_key(raw.get("key")) or _sanitize_channel_key(raw.get("id"))
    referrer = (
        _sanitize_public_url(raw.get("referrer"))
        or _sanitize_public_url(raw.get("http-referrer"))
        or _sanitize_public_url(raw.get("http_referrer"))
    )
    user_agent = (
        _clean_text(raw.get("user_agent"), 512)
        or _clean_text(raw.get("http-user-agent"), 512)
        or _clean_text(raw.get("http_user_agent"), 512)
    )
    notes = _clean_text(raw.get("notes"), 256)
    raw_source_type = _clean_text(raw.get("source_type"), 32).lower()
    source_type = raw_source_type if raw_source_type in _ALLOWED_SOURCE_TYPES else ""

    backup_urls: list[str] = []
    raw_backups = raw.get("backup_urls")
    if isinstance(raw_backups, (list, tuple)):
        seen_sigs = {_url_dedup_key(clean_url)}
        for candidate in raw_backups:
            clean_backup = _sanitize_public_url(candidate)
            if not clean_backup:
                continue
            sig = _url_dedup_key(clean_backup)
            if sig in seen_sigs:
                continue
            seen_sigs.add(sig)
            backup_urls.append(clean_backup)
            if len(backup_urls) >= MAX_BACKUP_URLS_PER_CHANNEL:
                break

    entry: dict[str, Any] = {
        "name": name,
        "url": clean_url,
        "group": group,
        "category": category,
        "logo": logo,
        "tvg_id": tvg_id,
    }
    if country:
        entry["country"] = country
    if language:
        entry["language"] = language
    if key:
        entry["key"] = key
    if backup_urls:
        entry["backup_urls"] = backup_urls
    if referrer:
        entry["referrer"] = referrer
    if user_agent:
        entry["user_agent"] = user_agent
    if notes:
        entry["notes"] = notes
    if source_type:
        entry["source_type"] = source_type
    return entry


def sanitize_inline_channels(
    raw_channels: Any,
    *,
    max_channels: int = MAX_INLINE_CHANNELS_PER_SOURCE,
) -> tuple[dict[str, Any], ...]:
    """Sanitize and deduplicate (by normalized URL) a sequence of inline channel dicts."""
    if raw_channels is None or isinstance(raw_channels, (str, bytes, dict)):
        return ()
    try:
        iterator = iter(raw_channels)
    except TypeError:
        return ()

    cap = max(0, int(max_channels))
    ordered: list[dict[str, Any]] = []
    by_sig: dict[tuple[str, str, int, str, str], dict[str, Any]] = {}
    for row in iterator:
        clean = sanitize_inline_channel(row)
        if clean is None:
            continue
        sig = _url_dedup_key(clean["url"])
        existing = by_sig.get(sig)
        if existing is not None:
            for field in ("group", "logo", "tvg_id", "country", "language", "referrer", "user_agent", "notes"):
                if not existing.get(field) and clean.get(field):
                    existing[field] = clean[field]
            extra_backups = clean.get("backup_urls")
            if extra_backups:
                cur_backups = list(existing.get("backup_urls") or ())
                seen_b = {sig, *(_url_dedup_key(u) for u in cur_backups)}
                for b_url in extra_backups:
                    if len(cur_backups) >= MAX_BACKUP_URLS_PER_CHANNEL:
                        break
                    b_sig = _url_dedup_key(b_url)
                    if b_sig not in seen_b:
                        seen_b.add(b_sig)
                        cur_backups.append(b_url)
                if cur_backups:
                    existing["backup_urls"] = cur_backups
            continue
        if len(ordered) >= cap:
            break
        by_sig[sig] = clean
        ordered.append(clean)
    return tuple(ordered)


def _make_url_source_key(url: str) -> str:
    return "custom-" + hashlib.sha256(url.encode("utf-8")).hexdigest()[:12]


def _make_inline_source_key(name: str, channels: tuple[dict[str, Any], ...]) -> str:
    url_part = "\n".join(sorted(ch["url"] for ch in channels))
    digest = hashlib.sha256((name.casefold() + "\n" + url_part).encode("utf-8")).hexdigest()[:12]
    return "custom-inline-" + digest


@dataclass(frozen=True)
class CustomLiveSource:
    key: str
    name: str
    url: str = ""
    added_at: float = 0.0
    channels: tuple[dict[str, Any], ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.channels, tuple):
            coerced = (
                tuple(_clone_channel_dict(ch) for ch in self.channels if isinstance(ch, dict))
                if self.channels
                else ()
            )
            object.__setattr__(self, "channels", coerced)

    @property
    def is_inline(self) -> bool:
        return bool(self.channels)

    @property
    def channel_count(self) -> int:
        return len(self.channels)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "key": self.key,
            "name": self.name,
            "url": self.url,
            "added_at": self.added_at,
        }
        if self.channels:
            payload["channels"] = [_clone_channel_dict(ch) for ch in self.channels]
        return payload

    def to_live_source(self) -> LiveSource:
        description = (
            f"用户导入的自定义频道源（内联 {len(self.channels)} 个公开频道）。"
            if self.channels and not self.url
            else "用户保存的自定义公开 M3U 订阅源。"
        )
        return LiveSource(
            key=self.key,
            name=self.name,
            region="自定义",
            description=description,
            playlist_url=self.url,
            default_country="国际",
        )

    def to_live_channels(self) -> tuple[LiveChannel, ...]:
        """Materialize sanitized inline channel entries into deduplicated :class:`LiveChannel` items."""
        if not self.channels:
            return ()
        provider = _clean_text(self.name, 128) or "自定义源"
        materialized: list[LiveChannel] = []
        seen_urls: set[tuple[str, str, int, str, str]] = set()
        seen_keys: set[str] = set()
        for raw in self.channels:
            clean = sanitize_inline_channel(raw)
            if clean is None:
                continue
            stream_url = clean["url"]
            sig = _url_dedup_key(stream_url)
            if sig in seen_urls:
                continue
            source_type, inferred_notes = _classify_stream_source(stream_url)
            if source_type is None:
                continue
            explicit_type = clean.get("source_type", "")
            if explicit_type in _ALLOWED_SOURCE_TYPES and source_type != "youtube_live":
                source_type = explicit_type
            raw_key = clean.get("key", "")
            ch_key = raw_key if (raw_key and raw_key not in seen_keys) else _channel_key(provider, stream_url)
            if ch_key in seen_keys:
                ch_key = _channel_key(f"{provider}:{len(materialized)}", stream_url)
            seen_urls.add(sig)
            seen_keys.add(ch_key)

            group = clean.get("group", "")
            category = clean.get("category") or (group.split(";")[0].strip() if group else "") or "自定义"
            country = clean.get("country") or "国际"
            notes = clean.get("notes", "")
            if inferred_notes:
                notes = f"{inferred_notes} | {notes}" if (notes and inferred_notes not in notes) else (notes or inferred_notes)
            backups = tuple(clean.get("backup_urls") or ())
            materialized.append(
                LiveChannel(
                    key=ch_key,
                    name=clean["name"],
                    provider=provider,
                    country=country,
                    language=clean.get("language") or "未知",
                    category=category[:64],
                    url=stream_url,
                    source_type=source_type,
                    logo=clean.get("logo", ""),
                    group=group[:128],
                    notes=notes[:256],
                    referrer=clean.get("referrer", ""),
                    user_agent=clean.get("user_agent", ""),
                    tvg_id=clean.get("tvg_id", ""),
                    backup_urls=backups,
                )
            )
        return tuple(materialized)


def sanitize_custom_source_dict(
    raw: Any,
    *,
    strict_url: bool = False,
    default_added_at: float = 0.0,
) -> CustomLiveSource | None:
    """Validate and normalize a Desktop M3U or Web inline-channel custom live source payload."""
    if isinstance(raw, CustomLiveSource):
        row: dict[str, Any] = raw.to_dict()
    elif isinstance(raw, dict):
        row = raw
    else:
        if strict_url:
            raise PublicHTTPURLError("自定义直播源格式无效")
        return None

    raw_url = str(row.get("url") or "").strip() if isinstance(row.get("url"), str) else ""
    clean_url = ""
    if raw_url:
        if strict_url:
            clean_url = _validate_public_url(raw_url)
        else:
            clean_url = _sanitize_public_url(raw_url)
    elif row.get("url") not in (None, ""):
        if strict_url:
            raise PublicHTTPURLError("请输入有效的 HTTP(S) 地址")

    clean_channels = sanitize_inline_channels(row.get("channels"))
    if not clean_url and not clean_channels:
        if strict_url:
            raise PublicHTTPURLError("自定义直播源缺少有效的公开 HTTP(S) 播放地址或频道")
        return None

    clean_name = _clean_text(row.get("name"), 120)
    if not clean_name:
        if clean_url:
            clean_name = clean_url.rsplit("/", 1)[-1].split("?", 1)[0][:32] or "自定义 M3U"
        else:
            clean_name = "自定义直播源"

    key = _sanitize_source_key(row.get("key")) or _sanitize_source_key(row.get("id"))
    if not key:
        key = _make_url_source_key(clean_url) if clean_url else _make_inline_source_key(clean_name, clean_channels)

    raw_ts = row.get("added_at") if row.get("added_at") is not None else row.get("updated_at")
    added_at = _normalize_timestamp(raw_ts, default=default_added_at)
    return CustomLiveSource(
        key=key,
        name=clean_name,
        url=clean_url,
        added_at=added_at,
        channels=clean_channels,
    )


def default_custom_sources_path() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    return (Path(base) if base else Path.home() / "AppData" / "Local") / "COZONE" / "live-custom-sources.json"


class LiveCustomSourceStore:
    """Thread-safe atomic JSON store for custom M3U URL and Web inline-channel live subscriptions."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else default_custom_sources_path()
        self._lock = threading.RLock()
        self._items: dict[str, CustomLiveSource] = {}
        self._load()

    def _load(self) -> None:
        try:
            with self.path.open("rb") as handle:
                raw_bytes = handle.read(MAX_CUSTOM_SOURCES_FILE_BYTES + 1)
            if len(raw_bytes) > MAX_CUSTOM_SOURCES_FILE_BYTES:
                return
            data = json.loads(raw_bytes.decode("utf-8-sig"))
        except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
            return
        if isinstance(data, dict):
            rows = data.get("sources", [])
        elif isinstance(data, list):
            rows = data
        else:
            return
        if not isinstance(rows, list):
            return
        loaded: dict[str, CustomLiveSource] = {}
        for row in rows:
            item = sanitize_custom_source_dict(row, strict_url=False, default_added_at=0.0)
            if item is None:
                continue
            self._insert_dedup(loaded, item)
            if len(loaded) >= MAX_CUSTOM_SOURCES:
                break
        self._items = loaded

    @staticmethod
    def _make_key(url: str) -> str:
        return _make_url_source_key(url)

    @staticmethod
    def _make_inline_key(name: str, channels: tuple[dict[str, Any], ...]) -> str:
        return _make_inline_source_key(name, channels)

    @staticmethod
    def _insert_dedup(items: dict[str, CustomLiveSource], item: CustomLiveSource) -> None:
        if item.url and not item.channels:
            sig = _url_dedup_key(item.url)
            dup_keys = [
                existing_key
                for existing_key, existing in items.items()
                if existing_key != item.key
                and existing.url
                and not existing.channels
                and _url_dedup_key(existing.url) == sig
            ]
            for dk in dup_keys:
                items.pop(dk, None)
        items[item.key] = item

    @staticmethod
    def _bounded_items(items: dict[str, CustomLiveSource]) -> dict[str, CustomLiveSource]:
        if len(items) <= MAX_CUSTOM_SOURCES:
            return items
        ordered = sorted(items.values(), key=lambda x: (x.added_at, x.key), reverse=True)[:MAX_CUSTOM_SOURCES]
        return {x.key: x for x in ordered}

    def _persist_items_locked(self, items: dict[str, CustomLiveSource]) -> None:
        ordered = sorted(items.values(), key=lambda x: (x.added_at, x.key), reverse=True)[:MAX_CUSTOM_SOURCES]
        payload = {"version": 1, "sources": [item.to_dict() for item in ordered]}
        serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                newline="\n",
                dir=self.path.parent,
                prefix=self.path.name + ".",
                suffix=".tmp",
                delete=False,
            ) as fh:
                tmp = Path(fh.name)
                fh.write(serialized)
                fh.flush()
                os.fsync(fh.fileno())
            for attempt in range(3):
                try:
                    os.replace(tmp, self.path)
                    break
                except PermissionError as exc:
                    if attempt >= 2 or getattr(exc, "errno", None) not in {errno.EACCES, errno.EPERM}:
                        raise
                    time.sleep(0.01)
            tmp = None
        finally:
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass

    def _persist_locked(self) -> None:
        self._persist_items_locked(self._items)

    def list_sources(self) -> list[CustomLiveSource]:
        with self._lock:
            return sorted(self._items.values(), key=lambda x: (x.added_at, x.key), reverse=True)

    def get_source(self, key: str) -> CustomLiveSource | None:
        clean_key = str(key or "").strip()
        if not clean_key:
            return None
        with self._lock:
            return self._items.get(clean_key)

    def add_source(
        self,
        name: str,
        url: str = "",
        *,
        channels: Iterable[dict[str, Any]] | None = None,
        key: str | None = None,
        added_at: float | None = None,
    ) -> CustomLiveSource:
        now_ts = time.time() if added_at is None else _normalize_timestamp(added_at, default=time.time())
        item = sanitize_custom_source_dict(
            {
                "key": key,
                "name": name,
                "url": url,
                "channels": channels,
                "added_at": now_ts,
            },
            strict_url=True,
            default_added_at=now_ts,
        )
        assert item is not None
        with self._lock:
            next_items = dict(self._items)
            self._insert_dedup(next_items, item)
            next_items = self._bounded_items(next_items)
            self._persist_items_locked(next_items)
            self._items = next_items
        return item

    def add_inline_source(
        self,
        name: str,
        channels: Iterable[dict[str, Any]],
        *,
        key: str | None = None,
        url: str = "",
        added_at: float | None = None,
    ) -> CustomLiveSource:
        """Validate, deduplicate, and atomically store a Web-origin inline-channel custom live source."""
        clean_channels = sanitize_inline_channels(channels)
        if not clean_channels:
            raise PublicHTTPURLError("内联自定义直播源缺少有效的公开 HTTP(S) 频道列表")
        return self.add_source(name, url=url, channels=clean_channels, key=key, added_at=added_at)

    def upsert_source(self, source: CustomLiveSource | dict[str, Any]) -> CustomLiveSource:
        """Validate and atomically insert or update a single Desktop or Web custom live source."""
        now_ts = time.time()
        item = sanitize_custom_source_dict(source, strict_url=True, default_added_at=now_ts)
        assert item is not None
        with self._lock:
            next_items = dict(self._items)
            self._insert_dedup(next_items, item)
            next_items = self._bounded_items(next_items)
            self._persist_items_locked(next_items)
            self._items = next_items
        return item

    def import_sources(
        self,
        sources: Iterable[CustomLiveSource | dict[str, Any]] | dict[str, Any],
        *,
        merge: bool = True,
    ) -> int:
        """Validate, deduplicate, and atomically import a batch of M3U URL and/or Web inline sources.

        Accepts either a list/iterable of source entries or a ``{"sources": [...]}`` envelope.
        Invalid or SSRF-only entries are filtered out cleanly; returns the count of valid sources imported.
        """
        if isinstance(sources, dict):
            rows: Any = sources.get("sources", [])
        else:
            rows = sources
        if rows is None or isinstance(rows, (str, bytes)):
            raise TypeError("sources must be an iterable of source dicts or a {'sources': [...]} mapping")

        now_ts = time.time()
        valid_items: list[CustomLiveSource] = []
        for idx, raw in enumerate(rows):
            item = sanitize_custom_source_dict(raw, strict_url=False, default_added_at=now_ts + idx * 1e-6)
            if item is not None:
                valid_items.append(item)

        with self._lock:
            next_items: dict[str, CustomLiveSource] = dict(self._items) if merge else {}
            imported_keys: set[str] = set()
            for item in valid_items:
                self._insert_dedup(next_items, item)
                imported_keys.add(item.key)
            next_items = self._bounded_items(next_items)
            self._persist_items_locked(next_items)
            self._items = next_items
        return len(imported_keys & next_items.keys())

    def remove_source(self, key: str) -> bool:
        with self._lock:
            if key not in self._items:
                return False
            next_items = dict(self._items)
            del next_items[key]
            self._persist_items_locked(next_items)
            self._items = next_items
            return True

    def materialize_channels(self, key: str | None = None) -> tuple[LiveChannel, ...]:
        """Materialize inline custom live channels as validated, deduplicated :class:`LiveChannel` tuples."""
        with self._lock:
            if key is not None:
                src = self._items.get(str(key).strip())
                return src.to_live_channels() if src is not None else ()
            sources = sorted(self._items.values(), key=lambda x: (x.added_at, x.key), reverse=True)
        out: list[LiveChannel] = []
        seen_urls: set[tuple[str, str, int, str, str]] = set()
        seen_keys: set[str] = set()
        for src in sources:
            if not src.channels:
                continue
            for ch in src.to_live_channels():
                sig = _url_dedup_key(ch.url)
                if sig in seen_urls:
                    continue
                if ch.key in seen_keys:
                    ch = LiveChannel(
                        key=_channel_key(f"{src.key}:{len(out)}", ch.url),
                        name=ch.name,
                        provider=ch.provider,
                        country=ch.country,
                        language=ch.language,
                        category=ch.category,
                        url=ch.url,
                        source_type=ch.source_type,
                        logo=ch.logo,
                        group=ch.group,
                        availability=ch.availability,
                        auth_required=ch.auth_required,
                        premium=ch.premium,
                        notes=ch.notes,
                        referrer=ch.referrer,
                        user_agent=ch.user_agent,
                        tvg_id=ch.tvg_id,
                        backup_urls=ch.backup_urls,
                    )
                seen_urls.add(sig)
                seen_keys.add(ch.key)
                out.append(ch)
        return tuple(out)

    def load(self) -> list[LiveChannel]:
        """Return all materialized inline custom live channels for LiveHub global search integration."""
        return list(self.materialize_channels())
