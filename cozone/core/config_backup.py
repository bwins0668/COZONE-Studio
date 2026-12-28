"""Complete Redacted Configuration Capsule (v1.0 Schema 3 backup, inspection & restore)."""
from __future__ import annotations

from contextlib import contextmanager
import copy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import errno
import hashlib
import io
import json
import math
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import secrets
import shutil
import sqlite3
import stat
import sys
import threading
import time
from typing import Any, Callable, Iterable
from urllib.parse import parse_qsl, quote as _url_quote, urlencode, urlsplit, urlunsplit
import zipfile

from .. import __version__
from . import db_pool_tuning as _db_pool_tuning
from . import durable as _durable
from . import settings as _settings
from .cinema_models import extract_year as _extract_cinema_year
from .cinema_models import make_item_key as _make_cinema_item_key
from .cinema_models import normalize_cinema_title as _normalize_cinema_title
from .cinema_store import CINEMA_DB_FILENAME, CinemaStore, detach_live_cinema_stores_for_path
from .live_health import (
    LiveHealthStore,
    default_health_path as _default_live_health_path,
    default_prefs_path as _default_live_prefs_path,
)
from .live_sources_store import default_custom_sources_path as _default_live_custom_sources_path

BACKUP_SCHEMA = 3
SUPPORTED_BACKUP_SCHEMAS: frozenset[int] = frozenset({1, 2, 3})
SUPPORTED_CAPSULE_SCHEMAS: frozenset[int] = frozenset({1, 2, 3, 4})
_WEB_APP_NAME = "COZONE-Web"
_WEB_CAPSULE_KEYS: frozenset[str] = frozenset(
    {
        "cinema_state",
        "cinema_progress",
        "cinema_skip_markers",
        "live_prefs",
        "live_state",
        "live_recent_channels",
        "last_channel_key",
        "live_custom_sources",
        "music_library_state",
        "music_playlists",
        "ebook_bookshelf",
        "ebook_progress",
        "ebook_bookmarks",
        "ebook_notes",
        "ebook_quotes",
        "ebook_prefs",
        "settings",
    }
)
_WEB_FLAT_SECTION_KEYS: frozenset[str] = _WEB_CAPSULE_KEYS
_FORBIDDEN_PROTO_KEYS: frozenset[str] = frozenset({"__proto__", "constructor", "prototype"})
_EBOOK_COLOR_ALIASES: dict[str, str] = {
    "amber": "sand",
    "yellow": "sand",
    "gold": "sand",
    "sand": "sand",
    "sage": "sage",
    "green": "sage",
    "mint": "sage",
    "lavender": "lavender",
    "purple": "lavender",
    "violet": "lavender",
    "clay": "clay",
    "rose": "clay",
    "pink": "clay",
    "red": "clay",
}
_WEB_EBOOK_FONT_TO_LABEL: dict[str, str] = {
    "serif": "宋体",
    "songti": "宋体",
    "kaiti": "楷体",
    "sans": "微软雅黑",
    "system": "微软雅黑",
    "mono": "微软雅黑",
}
_MUSIC_PROVIDER_TO_DESKTOP: dict[str, str] = {
    "qq": "tx",
    "qing_tx": "tx",
    "tencent": "tx",
    "qqmusic": "tx",
    "tx": "tx",
    "qing_wy": "wy",
    "netease": "wy",
    "wy": "wy",
}
_MUSIC_PROVIDER_TO_WEB: dict[str, str] = {
    "tx": "qq",
    "qing_tx": "qq",
    "tencent": "qq",
    "qqmusic": "qq",
    "qq": "qq",
    "qing_wy": "wy",
    "netease": "wy",
    "wy": "wy",
}

MAX_ZIP_ENTRIES = 64
MAX_ZIP_UNCOMPRESSED_BYTES = 32 * 1024 * 1024  # 32 MiB
MIN_FREE_DISK_HEADROOM_BYTES = 2 * 1024 * 1024  # 2 MiB preflight safety floor
_STREAM_CHUNK_BYTES = 64 * 1024
_FILE_ATTR_REPARSE_POINT = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))

MUSIC_LIBRARY_DB_FILENAME = "music_library.db"
EBOOK_LIBRARY_DB_FILENAME = "ebook_library.db"
COMIC_STATE_DB_FILENAME = "comic_state.db"
TASKS_SNAPSHOT_FILENAME = "tasks.json"
TASKS_READONLY_DELTA_FILENAME = "tasks_readonly_delta.json"
MUSIC_DOWNLOADER_PREFS_FILENAME = "music_downloader_prefs.json"
CUSTOM_MUSIC_SOURCES_FILENAME = "custom_music_sources.json"
_CINEMA_STATE_VIRTUAL = "cinema_state.json"
_MUSIC_LIBRARY_STATE_VIRTUAL = "music_library_state.json"
_EBOOK_LIBRARY_STATE_VIRTUAL = "ebook_library_state.json"
_COMIC_STATE_VIRTUAL = "comic_state.json"
HIFI_AUDIO_PREFS_FILENAME = "hifi_audio_prefs.json"
_HIFI_AUDIO_PREFS_VIRTUAL = "hifi_audio_prefs_sanitized.json"
_MUSIC_TASTE_SUMMARY_VIRTUAL = "music_taste_summary.json"
_CUSTOM_EBOOK_SOURCES_FILENAME = "custom_ebook_sources.json"
_EBOOK_SOURCE_STATE_FILENAME = "ebook_source_state.json"
_USER_PLAYLISTS_PREF_KEY = "user_playlists_v1"
_USER_PLAYLISTS_MIGRATED_PREF_KEY = "user_playlists_table_migrated_v1"
_LEGACY_PLAYLISTS_PREF_KEYS: frozenset[str] = frozenset(
    {_USER_PLAYLISTS_PREF_KEY, "user_playlists", "playlists"}
)
_PLAYLISTS_MIGRATION_MARKER_KEYS: frozenset[str] = frozenset(
    {_USER_PLAYLISTS_MIGRATED_PREF_KEY, "playlists_migrated", "user_playlists_migrated"}
)
_SQLITE_BUSY_TIMEOUT_MS = 5000
_SQLITE_SIDECAR_SUFFIXES: tuple[str, ...] = ("-wal", "-shm", "-journal")

_SENSITIVE_SETTING_KEYS: frozenset[str] = frozenset(
    {"proxy", "sites_proxy", "proxy_url", "cookies", "cookie_files", "tokens", "auth", "credentials"}
)
_SENSITIVE_KEY_FRAGMENTS: tuple[str, ...] = (
    "token",
    "cookie",
    "password",
    "passwd",
    "secret",
    "credential",
    "session_key",
    "api_key",
    "apikey",
    "private_key",
)
_SENSITIVE_QUERY_KEYS: frozenset[str] = frozenset(
    {
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "auth",
        "authorization",
        "key",
        "apikey",
        "api_key",
        "secret",
        "sig",
        "sign",
        "signature",
        "pwd",
        "pass",
        "passwd",
        "password",
        "cookie",
        "cookies",
        "session",
        "sessionid",
        "sessdata",
        "bili_jct",
        "jwt",
        "bearer",
        "cred",
        "credential",
        "ticket",
        "ak",
        "sk",
        "ukey",
        "sid",
        "session_id",
        "jsessionid",
        "phpsessid",
        "csrf",
        "xsrf",
        "csrf_token",
        "xsrf_token",
        "oauth_token",
        "skey",
        "p_skey",
        "bearer_token",
        "auth_token",
        "session_token",
        "pin",
        "welfare_pin",
        "auth_key",
        "vkey",
        "wssecret",
        "x-amz-signature",
        "x-amz-credential",
        "x-amz-security-token",
        "x-oss-signature",
        "q-signature",
    }
)
_FORBIDDEN_URL_SCHEMES: frozenset[str] = frozenset({"file", "javascript", "data", "vbscript"})
_CTRL_WS_EDGE_RE = re.compile(r"^[\x00-\x20\x7f]+|[\x00-\x20\x7f]+$")
_CTRL_WS_ALL_RE = re.compile(r"[\x00-\x20\x7f\s]+")
_RELATIVE_QUERY_URL_RE = re.compile(
    r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]*)?\?[^#\s]*="
)
_SNAPSHOT_URL_KEY_HINTS: tuple[str, ...] = (
    "url",
    "uri",
    "href",
    "link",
    "logo",
    "icon",
    "poster",
    "cover",
    "pic",
    "artwork",
    "thumb",
    "image",
    "img",
    "src",
    "stream",
    "epg",
    "endpoint",
    "homepage",
    "feed",
    "backup",
    "play",
    "preview",
)
_NULLABLE_LIST_FIELD_KEYS: frozenset[str] = frozenset(
    {
        "watches",
        "sources",
        "rules",
        "playlists",
        "tracks",
        "favorites",
        "bookmarks",
        "notes",
        "quotes",
        "channels",
        "recent_channels",
        "watchlist",
        "watch_history",
        "subscriptions",
        "items",
        "queue",
        "books",
        "reading_progress",
        "annotations",
        "collections",
        "book_collection_map",
        "custom_sources",
        "series_prefs",
        "shelf",
        "progress",
        "backup_urls",
    }
)
_LOCAL_AUDIO_PATH_KEYS: frozenset[str] = frozenset(
    {"path", "local_path", "file_path", "audio_path", "lrc_path", "cover_path", "folder"}
)
_EPHEMERAL_MEDIA_KEYS: frozenset[str] = frozenset(
    {"stream_url", "play_url", "audio_url", "media_url", "signed_url", "raw_url", "headers", "cookies", "cookie"}
)
_HIFI_FORBIDDEN_DEVICE_KEYS: frozenset[str] = frozenset(
    {"preferred_device_id", "device_id", "device_name", "display_name", "device_label"}
)
_TASTE_FORBIDDEN_PRIVATE_KEYS: frozenset[str] = frozenset(
    {
        "search_queries",
        "search_logs",
        "queries",
        "recent_seed_titles",
        "recent_track_ids",
        "artist_affinity",
        "disliked_tracks",
        "disliked_artists",
        *_LOCAL_AUDIO_PATH_KEYS,
        *_HIFI_FORBIDDEN_DEVICE_KEYS,
    }
)
_FORBIDDEN_EXACT_NAMES: frozenset[str] = frozenset(
    {
        "javdb_credentials.bin",
        "db_bookmarks.json",
        "db_p5_state.json",
        "db_cache_state.json",
        "password_vault.json",
        "cnhifi_account.bin",
        "zlib_account.bin",
        "notices.json",
        "search_history.json",
        "browser_bridge.json",
        "hifi_audio_prefs.json",
    }
)
_FORBIDDEN_PREFIXES: tuple[str, ...] = (
    "cookies",
    "cookie_",
    "cookie.",
    "proxy_secrets",
    "proxy_store",
    "vhub_web",
)
_FORBIDDEN_SUFFIXES: tuple[str, ...] = (
    ".bin",
    ".dpapi",
    ".key",
    ".pem",
    ".cookies",
    ".txt",
    ".db",
    ".sqlite",
)

_APP_DIR_JSON_FILES: tuple[str, ...] = (
    "settings.json",
    "netdisk_sources.json",
    "subscriptions.json",
    "keyword_watches.json",
    "resource_sources.json",
    "aggregation_sources.json",
    "cinema_sources.json",
    "vhub_modules.json",
    "vhub_sources.json",
    MUSIC_DOWNLOADER_PREFS_FILENAME,
    CUSTOM_MUSIC_SOURCES_FILENAME,
    "music_playlist_favorites.json",
    "music_last_session.json",
    "automation_rules.json",
    "library_playback.json",
)

_LIVE_JSON_FILES: tuple[str, ...] = (
    "live-prefs.json",
    "live-custom-sources.json",
)

_ALLOWED_BUNDLE_FILES: frozenset[str] = frozenset(
    (
        *_APP_DIR_JSON_FILES,
        *_LIVE_JSON_FILES,
        _CINEMA_STATE_VIRTUAL,
        _MUSIC_LIBRARY_STATE_VIRTUAL,
        _MUSIC_TASTE_SUMMARY_VIRTUAL,
        _HIFI_AUDIO_PREFS_VIRTUAL,
        _EBOOK_LIBRARY_STATE_VIRTUAL,
        _COMIC_STATE_VIRTUAL,
        TASKS_SNAPSHOT_FILENAME,
        "live_prefs.json",
        "live_custom_sources.json",
    )
)
_CANONICAL_SECTION_ORDER: tuple[str, ...] = (
    *_APP_DIR_JSON_FILES,
    *_LIVE_JSON_FILES,
    _CINEMA_STATE_VIRTUAL,
    _MUSIC_LIBRARY_STATE_VIRTUAL,
    _MUSIC_TASTE_SUMMARY_VIRTUAL,
    _HIFI_AUDIO_PREFS_VIRTUAL,
    _EBOOK_LIBRARY_STATE_VIRTUAL,
    _COMIC_STATE_VIRTUAL,
    TASKS_SNAPSHOT_FILENAME,
)
_CANONICAL_SECTION_RANK: dict[str, int] = {name: idx for idx, name in enumerate(_CANONICAL_SECTION_ORDER)}

_EBOOK_BOOK_COLS: tuple[str, ...] = (
    "book_id",
    "source_type",
    "provider_id",
    "source_name",
    "remote_id",
    "title",
    "subtitle",
    "authors_json",
    "isbn",
    "language",
    "publisher",
    "pub_year",
    "category",
    "description",
    "format",
    "file_path",
    "file_size",
    "content_sha256",
    "cover_path",
    "cover_url",
    "source_url",
    "total_chapters",
    "total_pages",
    "word_count",
    "status",
    "is_favorite",
    "tags_json",
    "added_at",
    "last_opened_at",
)

_EBOOK_TABLES: dict[str, tuple[str, ...]] = {
    "books": _EBOOK_BOOK_COLS,
    "reading_progress": (
        "book_id",
        "chapter_index",
        "page_index",
        "total_pages",
        "char_offset",
        "scroll_ratio",
        "progress_pct",
        "layout_mode",
        "zoom_factor",
        "reading_seconds",
        "updated_at",
    ),
    "bookmarks": (
        "bookmark_id",
        "book_id",
        "chapter_index",
        "page_index",
        "char_offset",
        "title",
        "excerpt",
        "created_at",
    ),
    "annotations": (
        "annotation_id",
        "book_id",
        "chapter_index",
        "chapter_title",
        "page_index",
        "start_offset",
        "end_offset",
        "quote_text",
        "note_text",
        "color_key",
        "created_at",
        "updated_at",
    ),
    "collections": (
        "collection_id",
        "name",
        "icon",
        "sort_order",
        "created_at",
    ),
    "book_collection_map": (
        "collection_id",
        "book_id",
        "added_at",
    ),
}

_COMIC_TABLES: dict[str, tuple[str, ...]] = {
    "shelf": ("source", "id", "title", "cover", "subtitle", "added"),
    "progress": ("source", "id", "chapter", "chapter_title", "page", "pages", "mode", "rtl", "at"),
}

_BEARER_VALUE_RE = re.compile(r"(?i)\bbearer\s+([A-Za-z0-9\-._~+/]{16,}=*)")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_KNOWN_SECRET_PREFIX_RE = re.compile(
    r"\b(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,}|"
    r"xox[baprs]-[A-Za-z0-9-]{16,}|AIza[A-Za-z0-9_-]{24,})\b"
)
_MATRIX_SESSION_RE = re.compile(
    r";(?:jsessionid|phpsessid|sid|session(?:_?id)?|token)=[^/;?#]*",
    re.IGNORECASE,
)
_USER_PROFILE_PREFIX_RE = re.compile(
    r"^(?:[A-Za-z]:)?[\\/]+(?:Users|home|Documents and Settings)[\\/]+[^\\/]+(?:[\\/]+|$)",
    re.IGNORECASE,
)
_WINDOWS_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:[\\/]+")
_EBOOK_SENSITIVE_SOURCE_KEYS: frozenset[str] = frozenset(
    {"cookie", "cookies", "loginurl", "loginui", "logincheckjs", "authorization", "x-auth-token", "x-api-key"}
)
_TASK_UNFINISHED_STATUSES: frozenset[str] = frozenset({"queued", "running", "paused"})

_CINEMA_TABLES: dict[str, tuple[str, ...]] = {
    "watch_history": (
        "item_key",
        "title",
        "poster_url",
        "source_id",
        "vod_id",
        "detail_url",
        "route_name",
        "episode_index",
        "episode_name",
        "episode_url",
        "position_ms",
        "duration_ms",
        "updated_at",
    ),
    "watchlist": (
        "item_key",
        "title",
        "poster_url",
        "source_id",
        "vod_id",
        "detail_url",
        "category",
        "year",
        "last_remarks",
        "latest_remarks",
        "has_update",
        "added_at",
        "checked_at",
    ),
    "series_prefs": (
        "item_key",
        "skip_intro_sec",
        "skip_outro_sec",
        "playback_rate",
        "aspect_mode",
        "volume",
        "muted",
        "updated_at",
    ),
}


def app_dir() -> Path:
    """Resolve active COZONE profile directory dynamically (respects test monkeypatches)."""
    return _settings.app_dir()


def _is_sensitive_key_name(key: str) -> bool:
    low = str(key or "").strip().lower()
    if not low:
        return False
    if low in _SENSITIVE_SETTING_KEYS:
        return True
    return any(frag in low for frag in _SENSITIVE_KEY_FRAGMENTS)


def _is_forbidden_artifact_name(raw_name: str) -> bool:
    norm = str(raw_name or "").replace("\\", "/").strip("/")
    if not norm:
        return False
    parts = [p.strip().lower() for p in norm.split("/") if p.strip()]
    for seg in parts:
        if seg in _FORBIDDEN_EXACT_NAMES or seg == "vhub_web" or seg == "cookies" or seg == "db-module":
            return True
        if any(seg.startswith(pref) for pref in _FORBIDDEN_PREFIXES):
            return True
    leaf = parts[-1]
    return any(leaf.endswith(suf) for suf in _FORBIDDEN_SUFFIXES)


def _check_safe_relative_name(raw_name: str, *, context: str = "备份条目") -> str:
    if not isinstance(raw_name, str) or not raw_name or "\x00" in raw_name:
        raise ValueError(f"{context}名称无效")
    if any(ord(ch) < 32 for ch in raw_name):
        raise ValueError(f"{context}包含非法控制字符: {raw_name!r}")
    if (
        raw_name.startswith(("/", "\\"))
        or ":" in raw_name
        or "\\" in raw_name
        or "/" in raw_name
        or raw_name in (".", "..")
        or ".." in raw_name
    ):
        raise ValueError(f"{context}包含不安全路径或子目录: {raw_name!r}")
    if PurePosixPath(raw_name).is_absolute() or PureWindowsPath(raw_name).is_absolute():
        raise ValueError(f"{context}不允许使用绝对路径: {raw_name!r}")
    return raw_name


def _shannon_entropy(text: str) -> float:
    if not text:
        return 0.0
    counts: dict[str, int] = {}
    for ch in text:
        counts[ch] = counts.get(ch, 0) + 1
    length = float(len(text))
    entropy = 0.0
    for cnt in counts.values():
        p = cnt / length
        entropy -= p * math.log2(p)
    return entropy


def _is_bearer_token_key(key: str) -> bool:
    low = str(key or "").strip().lower()
    if not low:
        return False
    if low in (
        "token",
        "tokens",
        "authorization",
        "x-auth-token",
        "x-api-key",
        "auth_header",
        "bearer",
        "bridge_token",
        "access_token",
        "refresh_token",
        "id_token",
        "session_token",
        "api_token",
        "auth_token",
        "bearer_token",
        "secret_token",
    ):
        return True
    return low.endswith("_token") or low.startswith("token_") or "bearer" in low


def _is_high_entropy_token_string(val: str) -> bool:
    s = str(val or "").strip()
    if len(s) < 16 or any(ch.isspace() for ch in s) or "://" in s:
        return False
    return _shannon_entropy(s) >= 3.3


def _find_high_entropy_bearer_issue(obj: Any, *, key_hint: str = "") -> str | None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            ks = str(k or "").strip()
            issue = _find_high_entropy_bearer_issue(v, key_hint=ks)
            if issue is not None:
                return issue
        return None
    if isinstance(obj, (list, tuple)):
        for item in obj:
            child_hint = key_hint if isinstance(item, str) else ""
            issue = _find_high_entropy_bearer_issue(item, key_hint=child_hint)
            if issue is not None:
                return issue
        return None
    if isinstance(obj, str):
        text = obj.strip()
        if not text:
            return None
        for m in _BEARER_VALUE_RE.finditer(text):
            tok = m.group(1)
            if _shannon_entropy(tok) >= 3.0:
                return f"检测到高熵 Bearer 凭据字段 ({key_hint or 'value'})"
        if _JWT_RE.search(text):
            return f"检测到 JWT 令牌凭据 ({key_hint or 'value'})"
        if _KNOWN_SECRET_PREFIX_RE.search(text):
            return f"检测到高熵密钥令牌 ({key_hint or 'value'})"
        if _is_bearer_token_key(key_hint):
            if text.lower().startswith("bearer "):
                rem = text[7:].strip()
                if len(rem) >= 12 and _shannon_entropy(rem) >= 3.0:
                    return f"检测到高熵 Bearer 凭据字段 ({key_hint})"
            if _is_high_entropy_token_string(text):
                return f"检测到高熵令牌字段 ({key_hint})"
    return None


def _assert_no_high_entropy_bearer_tokens(obj: Any, *, context: str = "备份包") -> None:
    issue = _find_high_entropy_bearer_issue(obj)
    if issue is not None:
        raise ValueError(f"{context}包含受禁止的高熵 Bearer/令牌凭据: {issue}")


def _assert_raw_blob_clean(raw: bytes, *, context: str = "压缩包条目") -> None:
    if not raw:
        return
    text = raw.decode("utf-8-sig", errors="ignore")
    if not text.strip():
        return
    try:
        parsed = json.loads(text)
    except (ValueError, RecursionError):
        parsed = None
    if parsed is not None:
        _assert_no_high_entropy_bearer_tokens(parsed, context=context)
        return
    _assert_no_high_entropy_bearer_tokens(text, context=context)


def validate_export_bundle(bundle: Any) -> None:
    """Validate an exported bundle dict, explicitly rejecting forbidden files (incl. browser_bridge.json) and bearer tokens."""
    if not isinstance(bundle, dict):
        raise ValueError("导出配置包格式无效：必须是 JSON 对象")
    files = bundle.get("files")
    if not isinstance(files, dict):
        raise ValueError("导出配置包缺少 files 字段")
    for fname in files:
        _check_safe_relative_name(fname, context="导出配置项")
        if _is_forbidden_artifact_name(fname):
            raise ValueError(f"导出配置包包含受禁止的敏感凭据文件: {fname}")
    hifi_sec = files.get(_HIFI_AUDIO_PREFS_VIRTUAL)
    if hifi_sec is not None:
        if not isinstance(hifi_sec, dict):
            raise ValueError(f"导出配置包 {_HIFI_AUDIO_PREFS_VIRTUAL} 格式无效：必须是 JSON 对象")
        for hk in hifi_sec:
            if str(hk or "").strip().lower() in _HIFI_FORBIDDEN_DEVICE_KEYS:
                raise ValueError(f"导出配置包包含受禁止的硬件设备标识字段: {hk}")
    taste_sec = files.get(_MUSIC_TASTE_SUMMARY_VIRTUAL)
    if taste_sec is not None:
        if not isinstance(taste_sec, dict):
            raise ValueError(f"导出配置包 {_MUSIC_TASTE_SUMMARY_VIRTUAL} 格式无效：必须是 JSON 对象")
        for tk in taste_sec:
            if str(tk or "").strip().lower() in _TASTE_FORBIDDEN_PRIVATE_KEYS:
                raise ValueError(f"导出配置包包含受禁止的隐私行为或路径字段: {tk}")
    music_dl_sec = files.get(MUSIC_DOWNLOADER_PREFS_FILENAME)
    if music_dl_sec is not None:
        if not isinstance(music_dl_sec, dict):
            raise ValueError(f"导出配置包 {MUSIC_DOWNLOADER_PREFS_FILENAME} 格式无效：必须是 JSON 对象")
        if bool(bundle.get("redacted", True)):
            for pk in _MUSIC_DOWNLOADER_PATH_KEYS:
                raw_p = music_dl_sec.get(pk)
                if isinstance(raw_p, str) and raw_p.strip() and _is_private_abs_path(raw_p):
                    raise ValueError(f"导出配置包包含受禁止的私有绝对路径字段: {pk}")
    _assert_no_high_entropy_bearer_tokens(bundle, context="导出配置包")


def _strip_user_profile_path(raw_path: str, *, root: Path | None = None) -> str:
    """Strip local user profile / app-dir / Windows drive prefixes while preserving portable relative subpath."""
    text = str(raw_path or "").strip()
    if not text:
        return ""
    norm = text.replace("\\", "/")
    candidates: list[str] = []
    if root is not None:
        candidates.append(os.path.abspath(os.fspath(root)))
    for env_key in ("APPDATA", "LOCALAPPDATA", "USERPROFILE", "HOME"):
        val = (os.environ.get(env_key) or "").strip()
        if val:
            candidates.append(val)
    try:
        home_str = os.fspath(Path.home())
        if home_str:
            candidates.append(home_str)
    except Exception:
        pass

    norm_candidates: list[str] = []
    seen_c: set[str] = set()
    for c in candidates:
        nc = c.replace("\\", "/").rstrip("/")
        if nc and nc.lower() not in seen_c:
            seen_c.add(nc.lower())
            norm_candidates.append(nc)
    norm_candidates.sort(key=len, reverse=True)

    low_norm = norm.lower()
    for pref in norm_candidates:
        pl = pref.lower()
        if low_norm == pl:
            return ""
        if low_norm.startswith(pl + "/"):
            norm = norm[len(pref) + 1 :]
            low_norm = norm.lower()
            break

    norm = _USER_PROFILE_PREFIX_RE.sub("", norm)
    norm = _WINDOWS_DRIVE_PREFIX_RE.sub("", norm)
    return norm.lstrip("/")


def _has_embedded_secret(text: str) -> bool:
    return bool(_BEARER_VALUE_RE.search(text) or _JWT_RE.search(text) or _KNOWN_SECRET_PREFIX_RE.search(text))


def _sanitize_http_url(raw: str) -> str:
    s = _CTRL_WS_EDGE_RE.sub("", str(raw or "").strip())
    if not s:
        return ""
    try:
        sp = urlsplit(s)
    except ValueError:
        return ""
    return _strip_url_secrets(s) if sp.scheme.lower() in ("http", "https") else ""


def _unwrap_web_proxy_image_url(raw: Any) -> str:
    """Unwrap relative or absolute ``/api/proxy/image?u=<encoded>`` image URLs to a sanitized ``http(s)://`` URL."""
    if not isinstance(raw, str):
        return ""
    cur = raw.strip()
    if not cur or any(ord(ch) < 32 for ch in cur):
        return ""
    for _ in range(4):
        try:
            sp = urlsplit(cur)
        except ValueError:
            return ""
        if sp.path.lower().rstrip("/") == "/api/proxy/image" and sp.query:
            inner = ""
            for k, v in parse_qsl(sp.query, keep_blank_values=False):
                if k == "u" and v.strip():
                    inner = v.strip()
                    break
            if not inner:
                return ""
            cur = inner
            continue
        break
    return _sanitize_http_url(cur)


def _normalize_timestamp_sec(raw: Any, *, default: float = 0.0) -> float:
    """Normalize epoch seconds, JS epoch milliseconds (>= 1e11), or ISO-8601 timestamps into float seconds."""
    if raw is None or isinstance(raw, bool):
        return float(default)
    if isinstance(raw, (int, float)):
        val = float(raw)
        if not math.isfinite(val) or val < 0.0:
            return float(default)
        if val == 0.0:
            return 0.0
        return val / 1000.0 if val >= 1e11 else val
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return float(default)
        try:
            num = float(text)
            if math.isfinite(num) and num >= 0.0:
                if num == 0.0:
                    return 0.0
                return num / 1000.0 if num >= 1e11 else num
        except ValueError:
            pass
        try:
            iso = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            ts = dt.timestamp()
            return ts if math.isfinite(ts) and ts >= 0.0 else float(default)
        except ValueError:
            return float(default)
    return float(default)


def _safe_nonneg_float(raw: Any, default: float = 0.0) -> float:
    if raw is None or isinstance(raw, bool):
        return float(default)
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return float(default)
    return val if math.isfinite(val) and val >= 0.0 else float(default)


def _safe_nonneg_int(raw: Any, default: int = 0) -> int:
    return max(0, int(round(_safe_nonneg_float(raw, float(default)))))


def _is_welfare_or_vhub_key(raw_key: Any) -> bool:
    low = str(raw_key or "").strip().lower()
    if not low:
        return False
    return low in ("welfare", "vhub") or low.startswith(("welfare:", "welfare_", "vhub:", "vhub_"))


def _is_welfare_or_private_web_record(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    if item.get("is_welfare") is True or item.get("welfare") is True:
        return True
    for k in ("source", "source_id", "provider_id", "owner", "kind", "tab", "section", "group", "category", "region"):
        if _is_welfare_or_vhub_key(item.get(k)):
            return True
    for k in ("id", "item_key", "book_id", "bookId", "key", "channel_key", "channel_id"):
        if _is_welfare_or_vhub_key(item.get(k)):
            return True
    return False


def _assert_no_proto_pollution(obj: Any, *, context: str = "备份包") -> None:
    seen: set[int] = set()
    stack: list[tuple[Any, int]] = [(obj, 0)]
    while stack:
        cur, depth = stack.pop()
        if depth > 64:
            raise ValueError(f"{context}嵌套层级超出安全上限")
        if isinstance(cur, dict):
            oid = id(cur)
            if oid in seen:
                continue
            seen.add(oid)
            for k, v in cur.items():
                ks = str(k)
                if ks in _FORBIDDEN_PROTO_KEYS:
                    raise ValueError(f"{context}包含受禁止的原型污染键: {ks}")
                stack.append((v, depth + 1))
        elif isinstance(cur, (list, tuple)):
            oid = id(cur)
            if oid in seen:
                continue
            seen.add(oid)
            for item in cur:
                stack.append((item, depth + 1))


def _normalize_music_provider_code(raw: Any, *, to_web: bool = False) -> str:
    code = str(raw or "").strip().lower()
    if not code:
        return ""
    table = _MUSIC_PROVIDER_TO_WEB if to_web else _MUSIC_PROVIDER_TO_DESKTOP
    return table.get(code, code)


def _normalize_music_track_id(raw_id: Any, *, source: str = "", rid: str = "", to_web: bool = False) -> str:
    clean = str(raw_id or "").strip()
    norm_src = _normalize_music_provider_code(source, to_web=to_web)
    clean_rid = str(rid or "").strip()
    if clean:
        if ":" in clean and "://" not in clean:
            pref, rest = clean.split(":", 1)
            norm_pref = _normalize_music_provider_code(pref, to_web=to_web)
            if norm_pref and rest.strip():
                return f"{norm_pref}:{rest.strip()}"
        return clean
    if norm_src and clean_rid:
        return f"{norm_src}:{clean_rid}"
    return ""


def _normalize_ebook_color_key(raw: Any) -> str:
    key = str(raw or "").strip().lower()
    return _EBOOK_COLOR_ALIASES.get(key, "sand")


def _normalize_music_track_entry(raw: dict, *, include_sensitive: bool = False) -> dict[str, Any]:
    """Normalize a Desktop or COZONE-Web music track dict into canonical Desktop format."""
    base = copy.deepcopy(raw) if include_sensitive else _redact_music_track_dict(raw)
    for lk in _LOCAL_AUDIO_PATH_KEYS:
        base.pop(lk, None)
    for ek in _EPHEMERAL_MEDIA_KEYS:
        base.pop(ek, None)
    base.pop("url", None)

    norm_src = _normalize_music_provider_code(base.get("source"))
    if norm_src:
        base["source"] = norm_src

    raw_rid = str(base.get("rid") or base.get("song_id") or base.get("mid") or "").strip()
    raw_tid = str(base.get("track_id") or base.get("id") or base.get("track_key") or "").strip()
    norm_tid = _normalize_music_track_id(raw_tid, source=norm_src, rid=raw_rid)
    if not norm_src and ":" in norm_tid and "://" not in norm_tid:
        pref, rest = norm_tid.split(":", 1)
        cand_src = _normalize_music_provider_code(pref)
        if cand_src in ("tx", "wy"):
            norm_src = cand_src
            base["source"] = norm_src
            if not raw_rid and rest.strip():
                raw_rid = rest.strip()
    if not raw_rid and norm_tid and ":" in norm_tid and "://" not in norm_tid:
        raw_rid = norm_tid.split(":", 1)[1].strip()

    if norm_tid:
        base["track_id"] = norm_tid
        if "id" in base or not raw_tid:
            base["id"] = norm_tid
    if raw_rid:
        if "rid" in base or "rid" in raw:
            base["rid"] = raw_rid
        if "song_id" not in base and ("rid" in raw or "mid" in raw):
            base["song_id"] = raw_rid

    if not base.get("title") and isinstance(raw.get("name"), str) and raw["name"].strip():
        base["title"] = raw["name"].strip()
    if not base.get("artist") and isinstance(raw.get("singer"), str) and raw["singer"].strip():
        base["artist"] = raw["singer"].strip()

    cover_candidate = ""
    for ck in ("cover_url", "cover", "pic_url", "pic", "artwork_url", "poster"):
        val = raw.get(ck)
        if isinstance(val, str) and val.strip():
            unwrapped = _unwrap_web_proxy_image_url(val)
            if unwrapped:
                cover_candidate = unwrapped
                break
    if cover_candidate:
        base["cover_url"] = cover_candidate
    base.pop("cover", None)

    if "duration_sec" not in base:
        dur = 0.0
        for dk in ("duration_sec", "duration_s", "duration"):
            cand = _safe_nonneg_float(raw.get(dk), 0.0)
            if cand > 0.0:
                dur = cand
                break
        if dur > 0.0:
            base["duration_sec"] = dur
    base.pop("duration", None)

    for ts_k in ("added_at", "updated_at", "favorited_at"):
        if ts_k in base and base[ts_k] is not None:
            base[ts_k] = _normalize_timestamp_sec(base[ts_k], default=0.0)

    if isinstance(base.get("alt_candidates"), list):
        norm_alts: list[dict[str, str]] = []
        for cand in base["alt_candidates"]:
            if not isinstance(cand, dict):
                continue
            cs = _normalize_music_provider_code(cand.get("source"))
            cr = str(cand.get("rid") or cand.get("song_id") or cand.get("mid") or "").strip()
            if cs and cr:
                norm_alts.append({"source": cs, "rid": cr})
        if norm_alts:
            base["alt_candidates"] = norm_alts
        else:
            base.pop("alt_candidates", None)

    base.pop("position", None)
    return base


def _dedupe_live_favorites(*lists: Iterable[Any]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for seq in lists:
        if not isinstance(seq, (list, tuple, set, frozenset)):
            continue
        for item in seq:
            if not isinstance(item, str):
                continue
            key = item.strip()
            low = key.lower()
            if (
                not key
                or len(key) > 256
                or "://" in key
                or any(ord(ch) < 32 for ch in key)
                or key in _FORBIDDEN_PROTO_KEYS
                or low in ("welfare", "vhub")
                or low.startswith(("welfare:", "welfare_", "vhub:", "vhub_"))
                or key in seen
            ):
                continue
            seen.add(key)
            out.append(key)
    return out


def _filter_url_query(
    raw_query: str,
    *,
    strip_all_query: bool = False,
    allowed_query_keys: frozenset[str] | None = None,
    preserve_braces: bool = False,
) -> str:
    if strip_all_query or not raw_query:
        return ""
    kept: list[tuple[str, str]] = []
    for k, v in parse_qsl(raw_query, keep_blank_values=True):
        kl = k.strip().lower()
        if not kl:
            continue
        if allowed_query_keys is not None:
            if kl not in allowed_query_keys:
                continue
        elif kl in _SENSITIVE_QUERY_KEYS or _is_sensitive_key_name(kl):
            continue
        elif _has_embedded_secret(v):
            continue
        kept.append((k, v))
    return urlencode(kept, doseq=True, safe="{}" if preserve_braces else "")


def _strip_url_secrets(
    url: str,
    *,
    strip_all_query: bool = False,
    allowed_query_keys: frozenset[str] | None = None,
    preserve_braces: bool = False,
) -> str:
    text = _CTRL_WS_EDGE_RE.sub("", str(url or "").strip())
    if not text:
        return ""
    compact_head = _CTRL_WS_ALL_RE.sub("", text).lower()
    if any(compact_head.startswith(f"{bad}:") for bad in _FORBIDDEN_URL_SCHEMES):
        return ""
    try:
        sp = urlsplit(text)
    except ValueError:
        return ""
    scheme = sp.scheme.lower()
    if scheme in _FORBIDDEN_URL_SCHEMES:
        return ""

    clean_path = _MATRIX_SESSION_RE.sub("", sp.path)
    clean_query = _filter_url_query(
        sp.query,
        strip_all_query=strip_all_query,
        allowed_query_keys=allowed_query_keys,
        preserve_braces=preserve_braces,
    )

    if scheme and sp.netloc:
        host = sp.hostname
        if not host:
            return ""
        try:
            port = sp.port
        except ValueError:
            return ""
        host_literal = f"[{host}]" if ":" in host and not host.startswith("[") else host
        clean_netloc = f"{host_literal}:{port}" if port is not None else host_literal
        return urlunsplit((scheme, clean_netloc, clean_path, clean_query, ""))

    if not scheme and sp.netloc:
        if "://" in text:
            return ""
        host = sp.hostname
        if not host:
            return ""
        try:
            port = sp.port
        except ValueError:
            return ""
        host_literal = f"[{host}]" if ":" in host and not host.startswith("[") else host
        clean_netloc = f"{host_literal}:{port}" if port is not None else host_literal
        return urlunsplit(("", clean_netloc, clean_path, clean_query, ""))

    if "://" in text or "@" in text:
        return ""
    return urlunsplit((scheme, "", clean_path, clean_query, ""))


def _sanitize_header_mapping(raw_headers: dict) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    for hk, hv in raw_headers.items():
        ks = str(hk or "").strip()
        kl = ks.lower()
        if not ks or kl in _EBOOK_SENSITIVE_SOURCE_KEYS or _is_sensitive_key_name(kl):
            continue
        if isinstance(hv, str) and _has_embedded_secret(hv):
            continue
        cleaned[ks] = copy.deepcopy(hv)
    return cleaned


def _sanitize_ebook_url(raw_url: str) -> str:
    text = str(raw_url or "").strip()
    if not text:
        return ""
    base_part = text
    opt_obj: dict[str, Any] | None = None
    comma_idx = text.find(",{")
    if comma_idx > 0:
        cand_json = text[comma_idx + 1 :].strip()
        try:
            parsed_opt = json.loads(cand_json)
            if isinstance(parsed_opt, dict):
                base_part = text[:comma_idx].strip()
                opt_obj = parsed_opt
        except (ValueError, RecursionError):
            opt_obj = None

    cleaned_url = _strip_url_secrets(base_part, preserve_braces=True)
    if opt_obj is None:
        return cleaned_url

    clean_opt: dict[str, Any] = {}
    for ok, ov in opt_obj.items():
        ks = str(ok or "").strip()
        kl = ks.lower()
        if not ks or kl in _EBOOK_SENSITIVE_SOURCE_KEYS or _is_sensitive_key_name(kl):
            continue
        if kl in ("header", "headers") and isinstance(ov, dict):
            sub_h = _sanitize_header_mapping(ov)
            if sub_h:
                clean_opt[ks] = sub_h
        elif isinstance(ov, str):
            if _has_embedded_secret(ov):
                continue
            clean_opt[ks] = _strip_url_secrets(ov, preserve_braces=True) if "://" in ov else ov
        elif isinstance(ov, dict):
            sub = _sanitize_header_mapping(ov)
            if sub:
                clean_opt[ks] = sub
        else:
            clean_opt[ks] = copy.deepcopy(ov)

    if clean_opt and cleaned_url:
        return f"{cleaned_url},{json.dumps(clean_opt, ensure_ascii=False, sort_keys=True, separators=(',', ':'))}"
    return cleaned_url


def _sanitize_custom_ebook_source(raw: dict, *, root: Path | None = None) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {}
    for k, v in raw.items():
        ks = str(k or "").strip()
        kl = ks.lower()
        if not ks or kl in _EBOOK_SENSITIVE_SOURCE_KEYS or _is_sensitive_key_name(kl):
            continue
        if kl in ("header", "headers"):
            if isinstance(v, dict):
                cleaned_h = _sanitize_header_mapping(v)
                if cleaned_h:
                    out[ks] = cleaned_h
            elif isinstance(v, str) and v.strip():
                try:
                    parsed_h = json.loads(v)
                    if isinstance(parsed_h, dict):
                        cleaned_h = _sanitize_header_mapping(parsed_h)
                        if cleaned_h:
                            out[ks] = json.dumps(cleaned_h, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                except (ValueError, RecursionError):
                    pass
            continue
        if isinstance(v, str):
            sv = v.strip()
            if _has_embedded_secret(sv):
                if "://" in sv:
                    out[ks] = _sanitize_ebook_url(sv)
                continue
            if "url" in kl or sv.lower().startswith(("http://", "https://", "file://")):
                out[ks] = _sanitize_ebook_url(sv)
            elif (
                kl in _LOCAL_AUDIO_PATH_KEYS
                or _USER_PROFILE_PREFIX_RE.match(sv)
                or _WINDOWS_DRIVE_PREFIX_RE.match(sv)
            ):
                out[ks] = _strip_user_profile_path(sv, root=root)
            else:
                out[ks] = v
        elif isinstance(v, dict):
            nested = _sanitize_custom_ebook_source(v, root=root)
            if nested is not None:
                out[ks] = nested
        elif isinstance(v, list):
            cleaned_list: list[Any] = []
            for item in v:
                if isinstance(item, dict):
                    sub = _sanitize_custom_ebook_source(item, root=root)
                    if sub is not None:
                        cleaned_list.append(sub)
                elif isinstance(item, str):
                    if _has_embedded_secret(item):
                        continue
                    cleaned_list.append(_sanitize_ebook_url(item) if "://" in item else item)
                else:
                    cleaned_list.append(copy.deepcopy(item))
            out[ks] = cleaned_list
        else:
            out[ks] = copy.deepcopy(v)
    return out if out else None


def _sanitize_vhub_url(
    url: str,
    *,
    allow_loopback_for_tests: bool = False,
    strict: bool = False,
) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    # Strip any userinfo, fragment, and all query tokens except MacCMS standard ac=list/detail.
    try:
        sp = urlsplit(raw)
    except ValueError as exc:
        if strict:
            raise ValueError(f"聚合视频源 URL 格式无效: {raw!r}") from exc
        return ""
    kept_ac: list[tuple[str, str]] = []
    if sp.query:
        for k, v in parse_qsl(sp.query, keep_blank_values=False):
            if k.strip().lower() == "ac" and v.strip().lower() in ("list", "detail"):
                kept_ac.append(("ac", v.strip().lower()))
    stripped = _strip_url_secrets(raw, strip_all_query=True)
    if not stripped:
        if strict:
            raise ValueError(f"聚合视频源 URL 无效: {raw!r}")
        return ""
    if kept_ac:
        sp2 = urlsplit(stripped)
        stripped = urlunsplit((sp2.scheme, sp2.netloc, sp2.path, urlencode(kept_ac), ""))

    from .vhub_models import validate_vhub_url

    try:
        return validate_vhub_url(
            stripped,
            allow_loopback_for_tests=allow_loopback_for_tests,
            resolve_dns=False,
        )
    except ValueError:
        if strict:
            raise
        return ""


_MACHINE_BOUND_SETTING_KEYS: frozenset[str] = frozenset({"out_dir", "bt_dir"})


def _redact_settings(data: dict, *, strip_machine_paths: bool = True) -> dict:
    cleaned = copy.deepcopy(data)
    for k in list(cleaned.keys()):
        if _is_sensitive_key_name(k):
            cleaned.pop(k, None)
            continue
        if strip_machine_paths and k in _MACHINE_BOUND_SETTING_KEYS:
            cleaned.pop(k, None)
            continue
        val = cleaned[k]
        if k == "proxy_custom" and isinstance(val, dict):
            sanitized_pc: dict[str, str] = {}
            for plat, purl in val.items():
                if isinstance(purl, str) and purl.strip():
                    safe_p = _strip_url_secrets(purl, strip_all_query=True)
                    if safe_p:
                        sanitized_pc[str(plat)] = safe_p
                elif isinstance(purl, str):
                    sanitized_pc[str(plat)] = ""
            cleaned[k] = sanitized_pc
        elif isinstance(val, dict):
            for sub_k in list(val.keys()):
                if _is_sensitive_key_name(sub_k):
                    val.pop(sub_k, None)
    return cleaned


def _redact_netdisk_sources(data: dict | list) -> dict | list:
    cleaned = copy.deepcopy(data)
    if isinstance(cleaned, dict) and "sources" in cleaned and cleaned["sources"] is None:
        cleaned["sources"] = []
    rows = cleaned.get("sources") if isinstance(cleaned, dict) else (cleaned if isinstance(cleaned, list) else None)
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict):
                continue
            if "token" in row:
                row["token"] = ""
            for uk in ("endpoint", "base_url", "url"):
                if isinstance(row.get(uk), str) and row[uk]:
                    row[uk] = _strip_url_secrets(row[uk])
            if isinstance(row.get("headers"), dict):
                for hk in list(row["headers"].keys()):
                    if _is_sensitive_key_name(hk) or hk.strip().lower() in ("authorization", "cookie"):
                        row["headers"].pop(hk, None)
    return cleaned


def _redact_vhub_modules(data: dict, *, strict: bool = False) -> dict:
    out: dict[str, dict[str, Any]] = {}
    for raw_key, slot in data.items():
        key = str(raw_key or "").strip()
        if not key or _is_forbidden_artifact_name(key) or _is_sensitive_key_name(key):
            continue
        if key.lower() in ("history", "playback_history", "bookmarks", "vhub_web"):
            continue
        if not isinstance(slot, dict):
            if strict:
                raise ValueError(f"vhub_modules.json 条目 {key!r} 必须是对象")
            continue
        allow_lb = bool(slot.get("allow_loopback_for_tests"))
        raw_url = str(slot.get("entry_url") or slot.get("url") or "").strip()
        safe_url = _sanitize_vhub_url(raw_url, allow_loopback_for_tests=allow_lb, strict=strict) if raw_url else ""
        entry: dict[str, Any] = {}
        if "enabled" in slot:
            entry["enabled"] = bool(slot["enabled"])
        if raw_url or "entry_url" in slot:
            entry["entry_url"] = safe_url
        if "note" in slot and isinstance(slot["note"], str):
            entry["note"] = slot["note"].strip()[:240]
        if allow_lb:
            entry["allow_loopback_for_tests"] = True
        out[key] = entry
    return out


def _redact_vhub_sources(data: dict, *, strict: bool = False) -> dict:
    raw_toggles = data.get("toggles")
    if raw_toggles is not None and not isinstance(raw_toggles, dict):
        if strict:
            raise ValueError("vhub_sources.json toggles 必须是对象")
        raw_toggles = {}
    raw_customs = data.get("custom_sources")
    if raw_customs is not None and not isinstance(raw_customs, list):
        if strict:
            raise ValueError("vhub_sources.json custom_sources 必须是数组")
        raw_customs = []

    toggles: dict[str, bool] = {}
    for k, v in (raw_toggles or {}).items():
        ks = str(k or "").strip()
        if ks and not _is_forbidden_artifact_name(ks) and not _is_sensitive_key_name(ks):
            toggles[ks] = bool(v)

    customs: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for row in raw_customs or ():
        if not isinstance(row, dict):
            if strict:
                raise ValueError("vhub_sources.json custom_sources 项必须是对象")
            continue
        key = str(row.get("key") or "").strip()
        raw_url = str(row.get("url") or row.get("entry_url") or "").strip()
        if not key or not raw_url or key in seen_keys:
            continue
        allow_lb = bool(row.get("allow_loopback_for_tests"))
        safe_url = _sanitize_vhub_url(raw_url, allow_loopback_for_tests=allow_lb, strict=strict)
        if not safe_url:
            continue
        seen_keys.add(key)
        item: dict[str, Any] = {
            "key": key,
            "title": str(row.get("title") or key).strip()[:120],
            "url": safe_url,
            "kind": str(row.get("kind") or "auto").strip(),
            "enabled": bool(row.get("enabled", True)),
        }
        if allow_lb:
            item["allow_loopback_for_tests"] = True
        customs.append(item)

    return {
        "schema": int(data.get("schema") or 1) if isinstance(data.get("schema"), int) else 1,
        "toggles": toggles,
        "custom_sources": customs,
    }


def _redact_music_track_dict(raw: dict) -> dict:
    out: dict[str, Any] = {}
    for k, v in raw.items():
        ks = str(k or "").strip()
        kl = ks.lower()
        if not ks or kl in _LOCAL_AUDIO_PATH_KEYS or kl in _EPHEMERAL_MEDIA_KEYS or _is_sensitive_key_name(kl):
            continue
        if kl in ("cover_url", "pic_url", "artwork_url", "cover", "pic"):
            if isinstance(v, str):
                safe_u = _unwrap_web_proxy_image_url(v)
                if safe_u:
                    out["cover_url" if kl in ("cover", "pic") else ks] = safe_u
            continue
        if kl == "url":
            # Never keep local paths or ephemeral signed stream URLs in music track snapshots.
            continue
        if kl in ("added_at", "updated_at", "favorited_at") and isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 1e11:
            out[ks] = _normalize_timestamp_sec(v, default=0.0)
            continue
        out[ks] = copy.deepcopy(v)
    return out


_MUSIC_DOWNLOADER_PATH_KEYS: frozenset[str] = frozenset(
    {"download_dir", "output_dir", "save_dir", "out_dir", "cache_dir"}
)
_MUSIC_DOWNLOADER_QUALITY_TIERS: frozenset[str] = frozenset(
    {"standard", "exhigh", "lossless", "hires", "dsd_master"}
)
_MUSIC_DOWNLOADER_NAMING_PRESETS: frozenset[str] = frozenset(
    {"artist_title", "title_artist", "album_numbered"}
)
_MUSIC_DOWNLOADER_CONCURRENCY_KEYS: frozenset[str] = frozenset(
    {"concurrency", "max_concurrent", "max_workers", "concurrent_downloads"}
)
_MUSIC_DOWNLOADER_BOOL_KEYS: frozenset[str] = frozenset(
    {
        "organize_by_artist",
        "write_lrc",
        "lrc_sidecar",
        "save_lrc",
        "embed_lyrics",
        "download_lrc",
        "embed_metadata",
        "embed_cover",
        "skip_existing",
    }
)


def _is_private_abs_path(raw: str) -> bool:
    text = str(raw or "").strip()
    if not text:
        return False
    low = text.lower()
    if low.startswith("file:"):
        return True
    if _USER_PROFILE_PREFIX_RE.match(text) or _WINDOWS_DRIVE_PREFIX_RE.match(text):
        return True
    if text.startswith(("\\\\", "//", "/")):
        return True
    if PureWindowsPath(text).is_absolute() or PurePosixPath(text).is_absolute():
        return True
    return False


def _sanitize_portable_subdir(raw: str, *, strip_machine_paths: bool = True) -> str:
    text = str(raw or "").strip()
    if not text or any(ord(ch) < 32 for ch in text) or _has_embedded_secret(text):
        return ""
    if text.lower().startswith("file:"):
        return ""
    if _is_private_abs_path(text):
        return "" if strip_machine_paths else text
    norm = text.replace("\\", "/").strip("/")
    if not norm or ":" in norm:
        return ""
    parts = [p.strip() for p in norm.split("/") if p.strip()]
    if not parts or any(p in (".", "..") for p in parts):
        return ""
    return "/".join(parts)[:180]


def _sanitize_naming_template(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or len(text) > 120 or any(ord(ch) < 32 for ch in text):
        return None
    if _has_embedded_secret(text):
        return None
    if text in _MUSIC_DOWNLOADER_NAMING_PRESETS:
        return text
    if _is_private_abs_path(text) or ":" in text:
        return None
    norm = text.replace("\\", "/")
    if any(seg.strip() in (".", "..") for seg in norm.split("/")):
        return None
    return text


def _sanitize_music_source_item(raw: dict, *, root: Path | None = None) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {}
    for k, v in raw.items():
        ks = str(k or "").strip()
        kl = ks.lower()
        if not ks:
            continue
        if kl in ("header", "headers"):
            if isinstance(v, dict):
                cleaned_h = _sanitize_header_mapping(v)
                if cleaned_h:
                    out[ks] = cleaned_h
            elif isinstance(v, str) and v.strip():
                try:
                    parsed_h = json.loads(v)
                    if isinstance(parsed_h, dict):
                        cleaned_h = _sanitize_header_mapping(parsed_h)
                        if cleaned_h:
                            out[ks] = json.dumps(cleaned_h, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                except (ValueError, RecursionError):
                    pass
            continue
        if (
            _is_sensitive_key_name(kl)
            or kl in _EBOOK_SENSITIVE_SOURCE_KEYS
            or kl in _EPHEMERAL_MEDIA_KEYS
            or kl in _LOCAL_AUDIO_PATH_KEYS
            or kl in _MUSIC_DOWNLOADER_PATH_KEYS
        ):
            continue
        if isinstance(v, str):
            sv = v.strip()
            if not sv:
                out[ks] = ""
                continue
            if _has_embedded_secret(sv):
                if "://" in sv:
                    safe_u = _strip_url_secrets(sv, preserve_braces=True)
                    if safe_u and not _has_embedded_secret(safe_u):
                        out[ks] = safe_u
                continue
            if sv.lower().startswith(("http://", "https://", "file://")) or ("url" in kl and "://" in sv):
                out[ks] = _strip_url_secrets(sv, preserve_braces=True)
            elif _USER_PROFILE_PREFIX_RE.match(sv) or _WINDOWS_DRIVE_PREFIX_RE.match(sv) or sv.startswith("\\\\"):
                continue
            else:
                out[ks] = v
        elif isinstance(v, dict):
            if not v:
                out[ks] = {}
            else:
                sub = _sanitize_music_source_item(v, root=root)
                if sub is not None:
                    out[ks] = sub
        elif isinstance(v, list):
            cleaned_list: list[Any] = []
            for item in v:
                if isinstance(item, dict):
                    sub = _sanitize_music_source_item(item, root=root)
                    if sub is not None:
                        cleaned_list.append(sub)
                elif isinstance(item, str):
                    si = item.strip()
                    if _has_embedded_secret(si):
                        continue
                    if si.lower().startswith(("http://", "https://", "file://")):
                        su = _strip_url_secrets(si, preserve_braces=True)
                        if su:
                            cleaned_list.append(su)
                    elif _USER_PROFILE_PREFIX_RE.match(si) or _WINDOWS_DRIVE_PREFIX_RE.match(si) or si.startswith("\\\\"):
                        continue
                    else:
                        cleaned_list.append(item)
                else:
                    cleaned_list.append(copy.deepcopy(item))
            out[ks] = cleaned_list
        else:
            out[ks] = copy.deepcopy(v)
    return out if out else None


def _redact_custom_music_sources(data: dict | list, *, root: Path | None = None) -> dict | list:
    if isinstance(data, list):
        out_list: list[dict[str, Any]] = []
        for item in data:
            if isinstance(item, dict):
                cleaned = _sanitize_music_source_item(item, root=root)
                if cleaned is not None:
                    out_list.append(cleaned)
        return out_list
    if not isinstance(data, dict):
        return {}
    cleaned_map: dict[str, Any] = {}
    for k, v in data.items():
        ks = str(k or "").strip()
        kl = ks.lower()
        if (
            not ks
            or _is_sensitive_key_name(kl)
            or kl in _EBOOK_SENSITIVE_SOURCE_KEYS
            or kl in _EPHEMERAL_MEDIA_KEYS
            or kl in _LOCAL_AUDIO_PATH_KEYS
            or kl in _MUSIC_DOWNLOADER_PATH_KEYS
        ):
            continue
        if kl == "sources" and (v is None or isinstance(v, list)):
            cleaned_map[ks] = (
                []
                if v is None
                else [
                    sub
                    for item in v
                    if isinstance(item, dict) and (sub := _sanitize_music_source_item(item, root=root)) is not None
                ]
            )
        elif isinstance(v, dict):
            if not v:
                cleaned_map[ks] = {}
            else:
                sub = _sanitize_music_source_item(v, root=root)
                if sub is not None:
                    cleaned_map[ks] = sub
        elif isinstance(v, list):
            cleaned_items: list[Any] = []
            for item in v:
                if isinstance(item, dict):
                    sub = _sanitize_music_source_item(item, root=root)
                    if sub is not None:
                        cleaned_items.append(sub)
                elif isinstance(item, str):
                    si = item.strip()
                    if not _has_embedded_secret(si) and not _is_private_abs_path(si):
                        cleaned_items.append(
                            _strip_url_secrets(si, preserve_braces=True)
                            if si.lower().startswith(("http://", "https://", "file://"))
                            else item
                        )
                else:
                    cleaned_items.append(copy.deepcopy(item))
            cleaned_map[ks] = cleaned_items
        elif isinstance(v, str):
            sv = v.strip()
            if _has_embedded_secret(sv):
                continue
            if sv.lower().startswith(("http://", "https://", "file://")):
                cleaned_map[ks] = _strip_url_secrets(sv, preserve_braces=True)
            elif not _is_private_abs_path(sv):
                cleaned_map[ks] = v
        else:
            cleaned_map[ks] = copy.deepcopy(v)
    return cleaned_map


def _redact_aggregation_sources(data: dict | list, *, root: Path | None = None) -> dict | list:
    return _redact_custom_music_sources(data, root=root)


def _redact_music_downloader_prefs(
    data: dict,
    *,
    strip_machine_paths: bool = True,
    root: Path | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in data.items():
        ks = str(k or "").strip()
        kl = ks.lower()
        if (
            not ks
            or _is_sensitive_key_name(kl)
            or kl in _EBOOK_SENSITIVE_SOURCE_KEYS
            or kl in _EPHEMERAL_MEDIA_KEYS
        ):
            continue
        if kl in _MUSIC_DOWNLOADER_PATH_KEYS or kl in _LOCAL_AUDIO_PATH_KEYS:
            if isinstance(v, str):
                safe_dir = _sanitize_portable_subdir(v, strip_machine_paths=strip_machine_paths)
                if safe_dir:
                    out[ks] = safe_dir
            continue
        if kl in ("default_quality", "quality_tier", "quality"):
            if isinstance(v, str):
                qv = v.strip().lower()
                if qv in _MUSIC_DOWNLOADER_QUALITY_TIERS:
                    out[ks] = qv
            continue
        if kl in ("naming_template", "filename_template", "folder_template"):
            tmpl = _sanitize_naming_template(v)
            if tmpl:
                out[ks] = tmpl
            continue
        if kl in _MUSIC_DOWNLOADER_CONCURRENCY_KEYS:
            if not isinstance(v, bool):
                try:
                    out[ks] = max(1, min(16, int(v)))
                except (TypeError, ValueError):
                    pass
            continue
        if kl in _MUSIC_DOWNLOADER_BOOL_KEYS:
            out[ks] = bool(v)
            continue
        if kl in ("custom_sources", "custom_music_sources", "music_sources", "sources"):
            if v is None:
                out[ks] = []
            elif isinstance(v, (list, dict)):
                out[ks] = _redact_custom_music_sources(v, root=root)
            continue
        if kl in (
            "enabled_sources",
            "disabled_sources",
            "preferred_sources",
            "source_priority",
            "source_enabled",
            "platform_filter",
        ):
            if v is None:
                if kl in ("enabled_sources", "disabled_sources", "preferred_sources", "source_priority"):
                    out[ks] = []
            elif isinstance(v, str):
                sv = v.strip()
                if sv and not _has_embedded_secret(sv) and not _is_private_abs_path(sv):
                    out[ks] = sv[:64]
            elif isinstance(v, list):
                out[ks] = [
                    x.strip()[:64]
                    for x in v
                    if isinstance(x, str)
                    and x.strip()
                    and not _has_embedded_secret(x)
                    and not _is_private_abs_path(x)
                ]
            elif isinstance(v, dict):
                clean_pref_map: dict[str, Any] = {}
                for sk, sv in v.items():
                    sk_s = str(sk or "").strip()[:64]
                    if not sk_s or _is_sensitive_key_name(sk_s):
                        continue
                    if isinstance(sv, str):
                        if _has_embedded_secret(sv) or _is_private_abs_path(sv):
                            continue
                        clean_pref_map[sk_s] = sv.strip()[:120]
                    elif isinstance(sv, (bool, int, float)) or sv is None:
                        clean_pref_map[sk_s] = sv
                out[ks] = clean_pref_map
            continue
        if isinstance(v, str):
            sv = v.strip()
            if _has_embedded_secret(sv):
                continue
            if sv.lower().startswith(("http://", "https://", "file://")):
                su = _strip_url_secrets(sv, preserve_braces=True)
                if su:
                    out[ks] = su
            elif strip_machine_paths and _is_private_abs_path(sv):
                continue
            else:
                out[ks] = v
        elif isinstance(v, dict):
            sub = _sanitize_music_source_item(v, root=root)
            if sub is not None:
                out[ks] = sub
        elif isinstance(v, list):
            cleaned_list: list[Any] = []
            for item in v:
                if isinstance(item, dict):
                    sub = _sanitize_music_source_item(item, root=root)
                    if sub is not None:
                        cleaned_list.append(sub)
                elif isinstance(item, str):
                    si = item.strip()
                    if not _has_embedded_secret(si) and not (strip_machine_paths and _is_private_abs_path(si)):
                        cleaned_list.append(
                            _strip_url_secrets(si, preserve_braces=True)
                            if si.lower().startswith(("http://", "https://", "file://"))
                            else item
                        )
                elif isinstance(item, (bool, int, float)) or item is None:
                    cleaned_list.append(item)
            out[ks] = cleaned_list
        elif isinstance(v, (bool, int, float)) or v is None:
            out[ks] = v
    return out


def _redact_music_last_session(data: dict) -> dict:
    cleaned: dict[str, Any] = {}
    for k, v in data.items():
        ks = str(k or "").strip()
        kl = ks.lower()
        if not ks or kl in _LOCAL_AUDIO_PATH_KEYS or kl in _EPHEMERAL_MEDIA_KEYS or _is_sensitive_key_name(kl):
            continue
        if kl in ("queue", "tracks", "items") and (v is None or isinstance(v, list)):
            cleaned[ks] = [] if v is None else [_redact_music_track_dict(item) for item in v if isinstance(item, dict)]
        elif kl in ("current", "active_track", "track") and isinstance(v, dict):
            cleaned[ks] = _redact_music_track_dict(v)
        elif kl == "cover_url" and isinstance(v, str):
            cleaned[ks] = _sanitize_http_url(v)
        elif kl in ("updated_at", "updatedat", "created_at", "ts") and v is not None:
            cleaned[ks] = _normalize_timestamp_sec(v, default=0.0)
        else:
            cleaned[ks] = copy.deepcopy(v)
    return cleaned


def _redact_keyword_watches(data: dict | list) -> dict | list:
    cleaned = copy.deepcopy(data)
    if isinstance(cleaned, dict) and "watches" in cleaned and cleaned["watches"] is None:
        cleaned["watches"] = []
    rows = cleaned.get("watches") if isinstance(cleaned, dict) else (cleaned if isinstance(cleaned, list) else None)
    if isinstance(rows, list):
        for w in rows:
            if not isinstance(w, dict):
                continue
            for k in list(w.keys()):
                if _is_sensitive_key_name(k):
                    w.pop(k, None)
            if "new_hits" in w and w["new_hits"] is None:
                w["new_hits"] = []
            nh = w.get("new_hits")
            if isinstance(nh, list):
                for hit in nh:
                    if isinstance(hit, dict):
                        for hk in list(hit.keys()):
                            if _is_sensitive_key_name(hk) and hk != "pwd":
                                hit.pop(hk, None)
    return cleaned


def _redact_automation_rules(data: dict | list, *, strip_machine_paths: bool = True) -> dict | list:
    cleaned = copy.deepcopy(data)
    if isinstance(cleaned, dict) and "rules" in cleaned and cleaned["rules"] is None:
        cleaned["rules"] = []
    rows = cleaned.get("rules") if isinstance(cleaned, dict) else (cleaned if isinstance(cleaned, list) else None)
    if isinstance(rows, list):
        for r in rows:
            if not isinstance(r, dict):
                continue
            for k in list(r.keys()):
                if _is_sensitive_key_name(k):
                    r.pop(k, None)
            if strip_machine_paths and "target_dir" in r:
                r["target_dir"] = ""
            if isinstance(r.get("webhook_url"), str) and r["webhook_url"]:
                r["webhook_url"] = _strip_url_secrets(r["webhook_url"])
    return cleaned


def _strip_local_path_to_basename(raw_path: str) -> str:
    text = str(raw_path or "").strip()
    if not text:
        return ""
    if "\\" in text or "/" in text or ":" in text:
        norm = text.replace("\\", "/").rstrip("/")
        leaf = norm.rsplit("/", 1)[-1]
        if leaf and ":" not in leaf:
            return leaf
        return ""
    return text


def _redact_playback_entry(entry: dict) -> dict:
    out: dict[str, Any] = {}
    for k, v in entry.items():
        ks = str(k or "").strip()
        kl = ks.lower()
        if not ks or kl in _LOCAL_AUDIO_PATH_KEYS or _is_sensitive_key_name(kl):
            continue
        if isinstance(v, str) and (
            PureWindowsPath(v).is_absolute() or PurePosixPath(v).is_absolute() or "\\" in v or ":/" in v
        ):
            leaf = _strip_local_path_to_basename(v)
            if leaf:
                out[ks] = leaf
            continue
        out[ks] = copy.deepcopy(v)
    return out


def _redact_library_playback(data: dict) -> dict:
    cleaned: dict[str, Any] = {}
    if isinstance(data.get("items"), dict):
        for k, v in data.items():
            if k == "items":
                continue
            if not _is_sensitive_key_name(str(k)):
                cleaned[k] = copy.deepcopy(v)
        redacted_items: dict[str, Any] = {}
        for raw_key, val in data["items"].items():
            if not isinstance(val, dict):
                continue
            safe_key = _strip_local_path_to_basename(str(raw_key))
            if not safe_key:
                continue
            redacted_items[safe_key] = _redact_playback_entry(val)
        cleaned["items"] = redacted_items
        return cleaned

    for raw_key, val in data.items():
        ks = str(raw_key or "").strip()
        if not ks or _is_sensitive_key_name(ks):
            continue
        if isinstance(val, dict):
            safe_key = _strip_local_path_to_basename(ks)
            if safe_key:
                cleaned[safe_key] = _redact_playback_entry(val)
        elif isinstance(val, str) and (
            PureWindowsPath(val).is_absolute() or PurePosixPath(val).is_absolute() or "\\" in val
        ):
            continue
        else:
            cleaned[ks] = copy.deepcopy(val)
    return cleaned


def _is_reparse_or_link(path: Path) -> bool:
    """Return True if ``path`` itself (unfollowed) is a symlink, NTFS junction, or reparse point."""
    try:
        if path.is_symlink():
            return True
    except (OSError, AttributeError):
        pass
    is_junc = getattr(path, "is_junction", None)
    if callable(is_junc):
        try:
            if is_junc():
                return True
        except (OSError, AttributeError):
            pass
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", None)
    if isinstance(attrs, int) and (attrs & _FILE_ATTR_REPARSE_POINT) != 0:
        return True
    return False


def _has_reparse_ancestor(path: Path) -> bool:
    """Return True if ``path`` or any ancestor directory is an NTFS junction/reparse point or unsafe symlink."""
    raw = Path(os.path.abspath(os.fspath(path)))
    cur = raw
    checked_nearest_existing_dir = False
    while True:
        is_junc = getattr(cur, "is_junction", None)
        if callable(is_junc):
            try:
                if is_junc():
                    return True
            except (OSError, AttributeError):
                pass
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            pass
        except OSError:
            return True
        else:
            attrs = getattr(st, "st_file_attributes", None)
            if isinstance(attrs, int) and (attrs & _FILE_ATTR_REPARSE_POINT) != 0:
                return True
            if cur == raw or not checked_nearest_existing_dir or os.name == "nt":
                if stat.S_ISLNK(st.st_mode):
                    return True
            if cur != raw:
                checked_nearest_existing_dir = True
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return False


def _reject_reparse_path(path: Path, *, context: str = "路径") -> Path:
    if _is_reparse_or_link(path) or _has_reparse_ancestor(path):
        raise ValueError(f"{context}包含不安全的符号链接、目录联接或重解析点: {path}")
    return path


def _is_safe_regular_file(path: Path) -> bool:
    return not _is_reparse_or_link(path) and not _has_reparse_ancestor(path) and path.is_file()


def _read_json(path: Path) -> dict | list | None:
    if _is_reparse_or_link(path) or _has_reparse_ancestor(path):
        return None
    if not path.is_file():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8-sig"))
        if isinstance(parsed, (dict, list)):
            return parsed
    except Exception:
        pass
    # Primary JSON is corrupt/truncated: fall back read-only to sibling .bak snapshot.
    bak = _durable.bak_path(path)
    if _is_safe_regular_file(bak):
        try:
            parsed_bak = json.loads(bak.read_text(encoding="utf-8-sig"))
            if isinstance(parsed_bak, (dict, list)):
                return parsed_bak
        except Exception:
            pass
    return None


class InsufficientDiskSpaceError(OSError):
    """Raised before staging or exporting when ``shutil.disk_usage`` reports insufficient free bytes."""

    def __init__(self, message: str, target: Path | str, *, required_bytes: int = 0, free_bytes: int = 0) -> None:
        super().__init__(errno.ENOSPC, message, os.fspath(target))
        self.required_bytes = int(required_bytes)
        self.free_bytes = int(free_bytes)


def serialize_capsule_json(payload: Any, *, compact: bool = True) -> str:
    """Deterministically serialize capsule JSON payload with sorted keys and compact separators."""
    if compact:
        return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2)


def _nearest_existing_dir(path: Path) -> Path:
    cur = Path(os.path.abspath(os.fspath(path)))
    while not cur.exists():
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    if cur.is_file():
        return cur.parent
    return cur


def check_target_disk_space(target_dir: Path, required_bytes: int, *, context: str = "恢复目标目录") -> int:
    """Preflight ``shutil.disk_usage`` on ``target_dir`` (or nearest existing parent) before any disk write."""
    probe = _nearest_existing_dir(target_dir)
    needed = max(1, int(required_bytes))
    try:
        usage = shutil.disk_usage(probe)
    except FileNotFoundError:
        probe = _nearest_existing_dir(probe.parent)
        usage = shutil.disk_usage(probe)
    free_bytes = int(getattr(usage, "free", 0))
    if free_bytes < needed:
        raise InsufficientDiskSpaceError(
            f"{context}磁盘可用空间不足（需要至少 {needed} 字节，当前仅剩 {free_bytes} 字节）",
            probe,
            required_bytes=needed,
            free_bytes=free_bytes,
        )
    return free_bytes


def _existing_file_and_sidecars_bytes(path: Path, *, is_sqlite: bool = False) -> int:
    total = 0
    suffixes = ("", *_SQLITE_SIDECAR_SUFFIXES) if is_sqlite else ("", _durable.BAK_SUFFIX)
    for suf in suffixes:
        cand = Path(f"{path}{suf}")
        try:
            if os.path.lexists(cand) and not _is_reparse_or_link(cand):
                total += max(0, int(cand.stat().st_size))
        except OSError:
            pass
    return total


def _estimate_restore_required_bytes(root: Path, validated: list[tuple[str, Any]], payload_bytes: int) -> int:
    existing_overhead = 0
    root_exists = False
    try:
        root_exists = root.is_dir() and not _is_reparse_or_link(root)
    except OSError:
        root_exists = False

    seen_music_db = False
    for fname, _data in validated:
        if fname == _CINEMA_STATE_VIRTUAL:
            db_sz = _existing_file_and_sidecars_bytes(root / CINEMA_DB_FILENAME, is_sqlite=True) if root_exists else 0
            existing_overhead += db_sz * 2 + 65_536
        elif fname in (_MUSIC_LIBRARY_STATE_VIRTUAL, _MUSIC_TASTE_SUMMARY_VIRTUAL):
            if not seen_music_db:
                db_sz = _existing_file_and_sidecars_bytes(root / MUSIC_LIBRARY_DB_FILENAME, is_sqlite=True) if root_exists else 0
                existing_overhead += db_sz * 2 + 65_536
                seen_music_db = True
        elif fname == _HIFI_AUDIO_PREFS_VIRTUAL:
            js_sz = _existing_file_and_sidecars_bytes(root / HIFI_AUDIO_PREFS_FILENAME) if root_exists else 0
            existing_overhead += js_sz * 2 + 4_096
        elif fname == _EBOOK_LIBRARY_STATE_VIRTUAL:
            db_sz = _existing_file_and_sidecars_bytes(root / EBOOK_LIBRARY_DB_FILENAME, is_sqlite=True) if root_exists else 0
            cs_sz = _existing_file_and_sidecars_bytes(root / _CUSTOM_EBOOK_SOURCES_FILENAME) if root_exists else 0
            st_sz = _existing_file_and_sidecars_bytes(root / _EBOOK_SOURCE_STATE_FILENAME) if root_exists else 0
            existing_overhead += db_sz * 2 + (cs_sz + st_sz) * 2 + 65_536
        elif fname == _COMIC_STATE_VIRTUAL:
            db_sz = _existing_file_and_sidecars_bytes(root / COMIC_STATE_DB_FILENAME, is_sqlite=True) if root_exists else 0
            existing_overhead += db_sz * 2 + 65_536
        elif fname not in ("live-prefs.json", "live-custom-sources.json"):
            js_sz = _existing_file_and_sidecars_bytes(root / fname) if root_exists else 0
            existing_overhead += js_sz * 2 + 4_096

    return MIN_FREE_DISK_HEADROOM_BYTES + max(4_096, int(payload_bytes)) * 3 + existing_overhead


def _write_json(path: Path, payload: Any, *, compact_capsule: bool = False) -> None:
    _reject_reparse_path(path, context="写入目标")
    text = serialize_capsule_json(payload, compact=True) if compact_capsule else json.dumps(payload, ensure_ascii=False, indent=2)
    encoded_len = len(text.encode("utf-8"))
    existing_len = _existing_file_and_sidecars_bytes(path)
    check_target_disk_space(
        path.parent,
        MIN_FREE_DISK_HEADROOM_BYTES + encoded_len * 2 + existing_len,
        context="配置导出目录",
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    _reject_reparse_path(path.parent, context="写入父目录")
    _reject_reparse_path(_durable.tmp_path(path), context="临时写入文件")
    _reject_reparse_path(_durable.bak_path(path), context="备份写入文件")
    _durable.atomic_write_text(path, text, encoding="utf-8", keep_bak=0)


def _resolve_live_file(fname: str, base_dir: Path | None) -> Path:
    canonical = "live-prefs.json" if fname in ("live-prefs.json", "live_prefs.json") else "live-custom-sources.json"
    if base_dir is not None:
        return Path(base_dir) / canonical
    if canonical == "live-prefs.json":
        return _default_live_prefs_path()
    return _default_live_custom_sources_path()


def _resolve_live_health_file(base_dir: Path | None) -> Path:
    if base_dir is not None:
        return Path(base_dir) / "live-health.json"
    return _default_live_health_path()


def _read_live_health_favorites(base_dir: Path | None, root: Path) -> list[str]:
    cand = _resolve_live_health_file(base_dir)
    if not _is_safe_regular_file(cand) and base_dir is None:
        cand = root / "live-health.json"
    if not _is_safe_regular_file(cand):
        return []
    store = LiveHealthStore(cand, flush_delay_sec=0.0)
    try:
        return sorted(store.favorites())
    finally:
        store.close()


def _sqlite_readonly_uri(db_path: Path) -> str:
    abs_path = Path(os.path.abspath(os.fspath(db_path)))
    posix = abs_path.as_posix()
    if not posix.startswith("/"):
        posix = "/" + posix
    encoded = _url_quote(posix, safe="/:")
    return f"file:{encoded}?mode=ro"


def _sql_exec_close(conn: sqlite3.Connection, sql: str) -> list[Any]:
    cur = conn.execute(sql)
    try:
        return cur.fetchall()
    finally:
        cur.close()


def _connect_sqlite_readonly(db_path: Path, *, busy_timeout_ms: int = _SQLITE_BUSY_TIMEOUT_MS) -> sqlite3.Connection:
    uri = _sqlite_readonly_uri(db_path)
    timeout_s = max(1.0, float(busy_timeout_ms) / 1000.0)
    conn = sqlite3.connect(uri, uri=True, timeout=timeout_s)
    conn.row_factory = sqlite3.Row
    try:
        _sql_exec_close(conn, f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
        _sql_exec_close(conn, "PRAGMA query_only=ON")
    except sqlite3.Error:
        conn.close()
        raise
    return conn


@contextmanager
def _readonly_sqlite_snapshot(db_path: Path):
    conn = _connect_sqlite_readonly(db_path)
    try:
        _sql_exec_close(conn, "BEGIN")
        yield conn
    finally:
        try:
            if conn.in_transaction:
                conn.rollback()
        except sqlite3.Error:
            pass
        conn.close()


def _export_sanitized_kv_prefs(
    conn: sqlite3.Connection,
    table: str,
    *,
    root: Path,
    include_sensitive: bool,
) -> dict[str, str]:
    prefs: dict[str, str] = {}
    try:
        pref_rows = _sql_exec_close(conn, f"SELECT key, value FROM {table} ORDER BY key ASC")
    except sqlite3.Error:
        return prefs
    for pr in pref_rows:
        pk = str(pr["key"] or "").strip()
        pv = str(pr["value"] or "")
        if not pk or _is_sensitive_key_name(pk):
            continue
        if not include_sensitive:
            if _has_embedded_secret(pv):
                continue
            if pv.strip().lower().startswith(("http://", "https://")):
                pv = _strip_url_secrets(pv)
            elif _USER_PROFILE_PREFIX_RE.match(pv) or _WINDOWS_DRIVE_PREFIX_RE.match(pv):
                pv = _strip_user_profile_path(pv, root=root)
        prefs[pk] = pv
    return prefs


def _remove_sqlite_sidecars(db_path: Path) -> None:
    for suf in _SQLITE_SIDECAR_SUFFIXES:
        side = Path(f"{db_path}{suf}")
        if os.path.lexists(side):
            os.unlink(side)


def _seed_staged_db_from_existing(target_db: Path, staged_db: Path) -> None:
    if not _is_safe_regular_file(target_db):
        return
    src_conn: sqlite3.Connection | None = None
    dst_conn: sqlite3.Connection | None = None
    try:
        src_conn = _connect_sqlite_readonly(target_db)
        dst_conn = sqlite3.connect(str(staged_db), timeout=5.0)
        _sql_exec_close(dst_conn, f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
        src_conn.backup(dst_conn)
    except sqlite3.Error as exc:
        if dst_conn is not None:
            try:
                dst_conn.close()
            except sqlite3.Error:
                pass
            dst_conn = None
        for p in (staged_db, *(Path(f"{staged_db}{s}") for s in _SQLITE_SIDECAR_SUFFIXES)):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        # Never fall back to an empty staged DB: committing it would replace (and
        # effectively wipe) the user's existing database.
        raise OSError(f"无法读取现有数据库，已中止恢复以免覆盖 ({target_db.name}): {exc}") from exc
    finally:
        if dst_conn is not None:
            try:
                dst_conn.close()
            except sqlite3.Error:
                pass
        if src_conn is not None:
            try:
                src_conn.close()
            except sqlite3.Error:
                pass


def _finalize_staged_sqlite_db(staged_db: Path) -> None:
    """Checkpoint WAL, switch to standalone main DB, verify PRAGMA quick_check, and remove staged sidecars."""
    if not staged_db.is_file():
        raise OSError(f"临时数据库文件未生成: {staged_db.name}")
    conn = sqlite3.connect(str(staged_db), timeout=5.0)
    try:
        _sql_exec_close(conn, f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
        try:
            _sql_exec_close(conn, "PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error:
            pass
        try:
            _sql_exec_close(conn, "PRAGMA journal_mode=DELETE")
        except sqlite3.Error:
            pass
        qrows = _sql_exec_close(conn, "PRAGMA quick_check(1)")
        row = qrows[0] if qrows else None
        if not row or str(row[0]).strip().lower() != "ok":
            raise ValueError(f"临时数据库完整性校验失败 ({staged_db.name}): {row[0] if row else 'empty'}")
    finally:
        conn.close()
    for suf in _SQLITE_SIDECAR_SUFFIXES:
        try:
            Path(f"{staged_db}{suf}").unlink(missing_ok=True)
        except OSError:
            pass
    if staged_db.stat().st_size < 100:
        raise ValueError(f"临时数据库文件异常过小: {staged_db.name}")
    with staged_db.open("rb") as fh:
        head = fh.read(16)
    if head != b"SQLite format 3\x00":
        raise ValueError(f"临时数据库头校验失败: {staged_db.name}")


def _stage_json_payload(stage_path: Path, payload: Any) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    json.loads(text)
    stage_path.parent.mkdir(parents=True, exist_ok=True)
    with open(stage_path, "w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        _durable._sync(fh.fileno())


@dataclass
class _StagedTarget:
    kind: str  # "json" | "db"
    dst: Path
    stage_path: Path
    section: str = ""
    keep_bak: bool = True


@dataclass
class _RollbackRecord:
    kind: str  # "json" | "db"
    dst: Path
    backups: dict[str, Path | None] = field(default_factory=dict)


def _restore_file_from_backup(backup_path: Path, dst: Path) -> None:
    # Atomic only: a truncating rewrite could leave ``dst`` half-written, and the
    # snapshot must stay intact whenever the restore does not fully succeed.
    os.replace(backup_path, dst)


def _restore_or_unlink(snap: Path | None, dst: Path) -> bool:
    """Roll ``dst`` back to ``snap`` (or remove it if it did not exist). Returns success."""
    try:
        if snap is not None and snap.is_file():
            _restore_file_from_backup(snap, dst)
        elif snap is None and os.path.lexists(dst):
            os.unlink(dst)
    except OSError:
        return False
    return True


class _RollbackIncompleteError(OSError):
    """Commit failed and at least one original could not be put back; snapshots were kept."""

    def __init__(self, message: str, *, retained_dir: Path, inside_stage: bool) -> None:
        super().__init__(message)
        self.retained_dir = retained_dir
        self.inside_stage = inside_stage


def _retain_rollback_dir(rollback_dir: Path) -> tuple[Path, bool]:
    """Move the rollback snapshots out of the (soon deleted) stage dir. Returns (dir, still_inside_stage)."""
    target = rollback_dir.parent.parent / f".restore-rollback.{time.strftime('%Y%m%d-%H%M%S')}.{secrets.token_hex(4)}"
    try:
        os.rename(rollback_dir, target)
        return target, False
    except OSError:
        return rollback_dir, True


def _run_staged_import(
    root: Path,
    context: str,
    stage_fn: Callable[[Path], tuple[int, list[_StagedTarget]]],
) -> int:
    _reject_reparse_path(root, context=context)
    root.mkdir(parents=True, exist_ok=True)
    stage_dir = root / f".restore-stage.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}"
    keep_stage = False
    try:
        count, staged = stage_fn(stage_dir)
        if staged:
            _commit_staged_targets(staged, stage_dir / "_rollback")
        return count
    except _RollbackIncompleteError as exc:
        keep_stage = exc.inside_stage
        raise
    finally:
        if not keep_stage:
            shutil.rmtree(stage_dir, ignore_errors=True)


def _detach_live_stores_for_db_path(target_path: Path) -> int:
    """Detach live CinemaStore / MusicLibraryStore / EbookStore / ComicStore handles on ``target_path`` before hot replace."""
    target_key = os.path.normcase(os.path.abspath(os.fspath(target_path)))
    detached = 0
    try:
        detached += int(detach_live_cinema_stores_for_path(target_path) or 0)
    except Exception:
        pass

    music_mod = sys.modules.get("cozone.core.music_library_store")
    if music_mod is not None:
        detach_music = getattr(music_mod, "detach_live_music_stores_for_path", None)
        if callable(detach_music):
            try:
                detached += int(detach_music(target_path) or 0)
            except Exception:
                pass

    comic_mod = sys.modules.get("cozone.core.comic_store")
    if comic_mod is not None:
        detach_comic = getattr(comic_mod, "detach_live_comic_stores_for_path", None)
        if callable(detach_comic):
            try:
                detached += int(detach_comic(target_path) or 0)
            except Exception:
                pass

    ebook_mod = sys.modules.get("cozone.core.ebook_store")
    if ebook_mod is not None:
        detach_ebook = getattr(ebook_mod, "detach_live_ebook_stores_for_path", None)
        if callable(detach_ebook):
            try:
                detached += int(detach_ebook(target_path) or 0)
            except Exception:
                pass
        else:
            # Inline fallback connecting seamlessly before/alongside G03's detach helper
            candidates: list[Any] = []
            shared_lock = getattr(ebook_mod, "_SHARED_STORES_LOCK", None)
            shared_map = getattr(ebook_mod, "_SHARED_EBOOK_STORES", None)
            if shared_lock is not None and shared_map is not None:
                try:
                    with shared_lock:
                        candidates.extend(shared_map.values())
                except Exception:
                    pass
            live_lock = getattr(ebook_mod, "_STORES_LOCK", None)
            live_set = getattr(ebook_mod, "_LIVE_EBOOK_STORES", None)
            if live_lock is not None and live_set is not None:
                try:
                    with live_lock:
                        candidates.extend(list(live_set))
                except Exception:
                    pass
            seen_ids: set[int] = set()
            for st in candidates:
                sid = id(st)
                if sid in seen_ids:
                    continue
                seen_ids.add(sid)
                st_path = getattr(st, "db_path", None)
                if st_path is None:
                    continue
                if os.path.normcase(os.path.abspath(os.fspath(st_path))) != target_key:
                    continue
                st_lock = getattr(st, "_lock", None)
                if st_lock is None:
                    continue
                try:
                    with st_lock:
                        conn = getattr(st, "_conn", None)
                        st._conn = None
                        st._closed = False
                        if conn is not None:
                            _db_pool_tuning.close_connection_safely(conn, checkpoint_truncate=True)
                            detached += 1
                except Exception:
                    pass
    return detached


def _commit_staged_targets(staged_items: list[_StagedTarget], rollback_dir: Path) -> None:
    """Atomically commit staged JSON and SQLite DB files with full rollback (including WAL/SHM sidecars).

    If the rollback itself cannot put an original back, the snapshots are retained on
    disk and :class:`_RollbackIncompleteError` names their location.
    """
    rollback_dir.mkdir(parents=True, exist_ok=True)
    committed: list[_RollbackRecord] = []
    try:
        for idx, item in enumerate(staged_items):
            dst = item.dst
            _reject_reparse_path(dst, context="恢复目标文件")
            dst.parent.mkdir(parents=True, exist_ok=True)
            _reject_reparse_path(dst.parent, context="恢复目标目录")

            if item.kind == "db":
                _detach_live_stores_for_db_path(dst)
                rec = _RollbackRecord(kind="db", dst=dst)
                for suf in ("", *_SQLITE_SIDECAR_SUFFIXES):
                    cur_p = Path(f"{dst}{suf}")
                    if os.path.lexists(cur_p):
                        _reject_reparse_path(cur_p, context="数据库文件")
                        snap_p = rollback_dir / f"db_{idx}_{dst.name}{suf}"
                        shutil.copy2(cur_p, snap_p)
                        rec.backups[suf] = snap_p
                    else:
                        rec.backups[suf] = None
                committed.append(rec)

                _remove_sqlite_sidecars(dst)
                _durable._replace(item.stage_path, dst, _durable.GUI_RETRIES, _durable.GUI_MAX_WAIT)
                _remove_sqlite_sidecars(dst)
            else:
                bak_p = _durable.bak_path(dst)
                _reject_reparse_path(bak_p, context="备份写入文件")
                rec = _RollbackRecord(kind="json", dst=dst)
                if os.path.lexists(dst):
                    snap_main = rollback_dir / f"json_{idx}_{dst.name}"
                    shutil.copy2(dst, snap_main)
                    rec.backups[""] = snap_main
                else:
                    rec.backups[""] = None
                if os.path.lexists(bak_p):
                    snap_bak = rollback_dir / f"json_{idx}_{bak_p.name}"
                    shutil.copy2(bak_p, snap_bak)
                    rec.backups[_durable.BAK_SUFFIX] = snap_bak
                else:
                    rec.backups[_durable.BAK_SUFFIX] = None
                committed.append(rec)

                if item.keep_bak and os.path.lexists(dst):
                    _durable._keep_backup(dst, 0)
                _durable._replace(item.stage_path, dst, _durable.GUI_RETRIES, _durable.GUI_MAX_WAIT)
    except BaseException as exc:
        failed: list[str] = []
        for rec in reversed(committed):
            if rec.kind == "db":
                _detach_live_stores_for_db_path(rec.dst)
                ok = True
                for suf in ("", *_SQLITE_SIDECAR_SUFFIXES):
                    cur_p = Path(f"{rec.dst}{suf}")
                    try:
                        if os.path.lexists(cur_p):
                            os.unlink(cur_p)
                    except OSError:
                        if rec.backups.get(suf) is not None:
                            ok = False
                for suf in ("", *_SQLITE_SIDECAR_SUFFIXES):
                    snap_p = rec.backups.get(suf)
                    if snap_p is not None and not _restore_or_unlink(snap_p, Path(f"{rec.dst}{suf}")):
                        ok = False
                if not ok:
                    failed.append(rec.dst.name)
            else:
                ok_main = _restore_or_unlink(rec.backups.get(""), rec.dst)
                ok_bak = _restore_or_unlink(rec.backups.get(_durable.BAK_SUFFIX), _durable.bak_path(rec.dst))
                if not (ok_main and ok_bak):
                    failed.append(rec.dst.name)
        if failed:
            retained, inside_stage = _retain_rollback_dir(rollback_dir)
            raise _RollbackIncompleteError(
                f"恢复失败且回滚未能还原 {', '.join(failed)}；原始文件快照已保留在: {retained}",
                retained_dir=retained,
                inside_stage=inside_stage,
            ) from exc
        raise


def _export_cinema_state(root: Path, *, include_sensitive: bool = False) -> dict | None:
    _reject_reparse_path(root, context="影院配置目录")
    db_path = root / CINEMA_DB_FILENAME
    if not _is_safe_regular_file(db_path):
        return None
    result: dict[str, list[dict]] = {}
    try:
        with _readonly_sqlite_snapshot(db_path) as conn:
            for table, cols in _CINEMA_TABLES.items():
                order_clause = " ORDER BY item_key ASC" if "item_key" in cols else ""
                try:
                    rows = _sql_exec_close(conn, f"SELECT {', '.join(cols)} FROM {table}{order_clause}")
                except sqlite3.Error:
                    rows = []
                items: list[dict[str, Any]] = []
                for row in rows:
                    rec = {c: row[c] for c in cols}
                    if not include_sensitive:
                        for uk in ("poster_url", "detail_url", "episode_url"):
                            if isinstance(rec.get(uk), str) and rec[uk]:
                                rec[uk] = _strip_url_secrets(rec[uk])
                    items.append(rec)
                result[table] = items
    except sqlite3.Error:
        return None
    if not any(result.values()):
        return None
    return result


def _normalize_cinema_state(
    data: dict,
    *,
    skip_markers: dict | None = None,
    now_ts: float | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Normalize Desktop and COZONE-Web cinema watch_history, watchlist & series_prefs/cinema_skip_markers."""
    now = time.time() if now_ts is None else float(now_ts)
    norm_history: list[dict[str, Any]] = []
    raw_hist = data.get("watch_history")
    if isinstance(raw_hist, list):
        for row in raw_hist:
            if not isinstance(row, dict) or _is_welfare_or_private_web_record(row):
                continue
            src = str(row.get("source_id") if row.get("source_id") is not None else (row.get("source") or "")).strip()
            vid = str(row.get("vod_id") if row.get("vod_id") is not None else (row.get("vodId") or "")).strip()
            ikey = str(row.get("item_key") or row.get("id") or (f"{src}:{vid}" if (src and vid) else "")).strip()
            if not ikey:
                continue
            title = str(row.get("title") or ikey).strip() or ikey
            poster = ""
            for pk in ("poster_url", "poster", "proxy_poster", "cover", "pic"):
                val = row.get(pk)
                if isinstance(val, str) and val.strip():
                    poster = _unwrap_web_proxy_image_url(val)
                    if poster:
                        break
            if row.get("position_ms") is not None:
                pos_ms = _safe_nonneg_int(row.get("position_ms"), 0)
            else:
                pos_s = _safe_nonneg_float(
                    row.get("pos_sec")
                    if row.get("pos_sec") is not None
                    else (row.get("position_sec") if row.get("position_sec") is not None else row.get("posSec")),
                    0.0,
                )
                pos_ms = max(0, int(round(pos_s * 1000.0)))
            if row.get("duration_ms") is not None:
                dur_ms = _safe_nonneg_int(row.get("duration_ms"), 0)
            else:
                dur_s = _safe_nonneg_float(
                    row.get("duration_sec")
                    if row.get("duration_sec") is not None
                    else (row.get("durationSec") if row.get("durationSec") is not None else row.get("duration")),
                    0.0,
                )
                dur_ms = max(0, int(round(dur_s * 1000.0)))
            ep_name = str(
                row.get("episode_name")
                if row.get("episode_name") is not None
                else (row.get("episode_title") if row.get("episode_title") is not None else (row.get("episodeTitle") or ""))
            ).strip()
            ep_url = _strip_url_secrets(str(row.get("episode_url") or row.get("episodeUrl") or ""))
            detail_url = _strip_url_secrets(str(row.get("detail_url") or ""))
            upd = _normalize_timestamp_sec(
                row.get("updated_at") if row.get("updated_at") is not None else row.get("updatedAt"),
                default=now,
            )
            norm_history.append(
                {
                    "item_key": ikey,
                    "title": title,
                    "poster_url": poster,
                    "source_id": src,
                    "vod_id": vid,
                    "detail_url": detail_url,
                    "route_name": str(row.get("route_name") or "").strip(),
                    "episode_index": _safe_nonneg_int(row.get("episode_index"), 0),
                    "episode_name": ep_name,
                    "episode_url": ep_url,
                    "position_ms": pos_ms,
                    "duration_ms": dur_ms,
                    "updated_at": upd if upd > 0.0 else now,
                }
            )

    norm_watchlist: list[dict[str, Any]] = []
    raw_wl = data.get("watchlist")
    if isinstance(raw_wl, list):
        for row in raw_wl:
            if not isinstance(row, dict) or _is_welfare_or_private_web_record(row):
                continue
            src = str(row.get("source_id") if row.get("source_id") is not None else (row.get("source") or "")).strip()
            vid = str(row.get("vod_id") if row.get("vod_id") is not None else (row.get("vodId") or "")).strip()
            ikey = str(row.get("item_key") or row.get("id") or (f"{src}:{vid}" if (src and vid) else "")).strip()
            if not ikey:
                continue
            title = str(row.get("title") or ikey).strip() or ikey
            poster = ""
            for pk in ("poster_url", "poster", "proxy_poster", "cover", "pic"):
                val = row.get(pk)
                if isinstance(val, str) and val.strip():
                    poster = _unwrap_web_proxy_image_url(val)
                    if poster:
                        break
            remarks = str(row.get("remarks") or "").strip()
            last_rem = str(row.get("last_remarks") if row.get("last_remarks") is not None else remarks).strip()
            latest_rem = str(
                row.get("latest_remarks") if row.get("latest_remarks") is not None else (remarks or last_rem)
            ).strip()
            added_at = _normalize_timestamp_sec(
                row.get("added_at")
                if row.get("added_at") is not None
                else (row.get("updated_at") if row.get("updated_at") is not None else row.get("created_at")),
                default=now,
            )
            checked_at = _normalize_timestamp_sec(row.get("checked_at"), default=0.0)
            norm_watchlist.append(
                {
                    "item_key": ikey,
                    "title": title,
                    "poster_url": poster,
                    "source_id": src,
                    "vod_id": vid,
                    "detail_url": _strip_url_secrets(str(row.get("detail_url") or "")),
                    "category": str(
                        row.get("category") if row.get("category") is not None else (row.get("genre") or "")
                    ).strip(),
                    "year": str(row.get("year") or "").strip(),
                    "last_remarks": last_rem,
                    "latest_remarks": latest_rem,
                    "has_update": int(bool(row.get("has_update", 0))),
                    "added_at": added_at if added_at > 0.0 else now,
                    "checked_at": checked_at,
                }
            )

    series_by_key: dict[str, dict[str, Any]] = {}
    raw_sp = data.get("series_prefs")
    if isinstance(raw_sp, list):
        for row in raw_sp:
            if not isinstance(row, dict) or _is_welfare_or_private_web_record(row):
                continue
            ikey = str(row.get("item_key") or row.get("id") or "").strip()
            if not ikey:
                continue
            intro = _safe_nonneg_int(
                row.get("skip_intro_sec")
                if row.get("skip_intro_sec") is not None
                else (row.get("introSec") if row.get("introSec") is not None else row.get("intro_sec")),
                0,
            )
            outro = _safe_nonneg_int(
                row.get("skip_outro_sec")
                if row.get("skip_outro_sec") is not None
                else (row.get("outroSec") if row.get("outroSec") is not None else row.get("outro_sec")),
                0,
            )
            rate = _safe_nonneg_float(row.get("playback_rate"), 1.0)
            if rate <= 0.0:
                rate = 1.0
            vol = _safe_nonneg_int(row.get("volume"), 85) if row.get("volume") is not None else 85
            upd = _normalize_timestamp_sec(
                row.get("updated_at") if row.get("updated_at") is not None else row.get("updatedAt"),
                default=now,
            )
            series_by_key[ikey] = {
                "item_key": ikey,
                "skip_intro_sec": intro,
                "skip_outro_sec": outro,
                "playback_rate": rate,
                "aspect_mode": str(row.get("aspect_mode") or "fit").strip() or "fit",
                "volume": min(100, vol),
                "muted": int(bool(row.get("muted", 0))),
                "updated_at": upd if upd > 0.0 else now,
            }

    markers_src = skip_markers if isinstance(skip_markers, dict) else (
        data.get("cinema_skip_markers") if isinstance(data.get("cinema_skip_markers"), dict) else None
    )
    if isinstance(markers_src, dict):
        for raw_key, marker in markers_src.items():
            if not isinstance(marker, dict) or _is_welfare_or_private_web_record(marker):
                continue
            ikey = str(raw_key or "").strip()
            low_k = ikey.lower()
            if not ikey or low_k.startswith(("welfare:", "welfare_", "vhub:", "vhub_")):
                continue
            intro = _safe_nonneg_int(
                marker.get("skip_intro_sec")
                if marker.get("skip_intro_sec") is not None
                else (marker.get("introSec") if marker.get("introSec") is not None else marker.get("intro_sec")),
                0,
            )
            outro = _safe_nonneg_int(
                marker.get("skip_outro_sec")
                if marker.get("skip_outro_sec") is not None
                else (marker.get("outroSec") if marker.get("outroSec") is not None else marker.get("outro_sec")),
                0,
            )
            upd = _normalize_timestamp_sec(
                marker.get("updated_at") if marker.get("updated_at") is not None else marker.get("updatedAt"),
                default=now,
            )
            prev = series_by_key.get(ikey)
            if prev is not None:
                prev["skip_intro_sec"] = intro
                prev["skip_outro_sec"] = outro
                if upd > prev["updated_at"]:
                    prev["updated_at"] = upd
            else:
                series_by_key[ikey] = {
                    "item_key": ikey,
                    "skip_intro_sec": intro,
                    "skip_outro_sec": outro,
                    "playback_rate": 1.0,
                    "aspect_mode": "fit",
                    "volume": 85,
                    "muted": 0,
                    "updated_at": upd if upd > 0.0 else now,
                }

    return {
        "watch_history": norm_history,
        "watchlist": norm_watchlist,
        "series_prefs": list(series_by_key.values()),
    }


def _cinema_work_base_and_year(row: dict[str, Any]) -> tuple[str, str]:
    title = str(row.get("title") or "").strip()
    ikey = str(row.get("item_key") or "").strip()
    yr = _extract_cinema_year(title)
    if not yr and "|" in ikey:
        yr = _extract_cinema_year(ikey.split("|", 1)[1])
    base = ""
    if title:
        t_key = _make_cinema_item_key(title, "")
        base = t_key.split("|", 1)[0].strip().lower() or _normalize_cinema_title(title)
    if not base and ikey:
        base = ikey.split("|", 1)[0].strip().lower()
    return base, yr


def _cinema_years_within_one(y1: str, y2: str) -> bool:
    if not y1 or not y2:
        return True
    try:
        return abs(int(y1) - int(y2)) <= 1
    except ValueError:
        return True


def _stage_cinema_state(root: Path, stage_dir: Path, data: dict) -> tuple[int, _StagedTarget | None]:
    if not isinstance(data, dict):
        return 0, None
    _reject_reparse_path(root, context="影院配置目录")
    target_db = _reject_reparse_path(root / CINEMA_DB_FILENAME, context="影院状态数据库")
    db_stage_dir = stage_dir / "cinema"
    db_stage_dir.mkdir(parents=True, exist_ok=True)
    staged_db = db_stage_dir / CINEMA_DB_FILENAME
    _seed_staged_db_from_existing(target_db, staged_db)

    normalized = _normalize_cinema_state(data)
    store = CinemaStore(base_dir=db_stage_dir)
    try:

        def _op(conn: sqlite3.Connection) -> int:
            count = 0
            with conn:
                # 1. watch_history: work-level cross-source merge by item_key, (source_id, vod_id), or (title, +-1 yr)
                hist_cols = _CINEMA_TABLES["watch_history"]
                hist_rows = normalized.get("watch_history")
                if isinstance(hist_rows, list) and hist_rows:
                    existing_cur = conn.execute(f"SELECT {', '.join(hist_cols)} FROM watch_history")
                    try:
                        existing_rows = existing_cur.fetchall()
                    finally:
                        existing_cur.close()
                    merged_by_key: dict[str, dict[str, Any]] = {}
                    for er in existing_rows:
                        er_dict = {c: er[c] for c in hist_cols}
                        ek = str(er_dict.get("item_key") or "").strip()
                        if ek:
                            merged_by_key[ek] = er_dict

                    def _find_work_match(inc: dict[str, Any]) -> str | None:
                        inc_key = str(inc.get("item_key") or "").strip()
                        if inc_key and inc_key in merged_by_key:
                            return inc_key
                        inc_src = str(inc.get("source_id") or "").strip()
                        inc_vid = str(inc.get("vod_id") or "").strip()
                        if inc_src and inc_vid:
                            best_k: str | None = None
                            best_ts = -1.0
                            for ek, ed in merged_by_key.items():
                                if (
                                    str(ed.get("source_id") or "").strip() == inc_src
                                    and str(ed.get("vod_id") or "").strip() == inc_vid
                                ):
                                    ts = float(ed.get("updated_at") or 0.0)
                                    if best_k is None or ts > best_ts:
                                        best_k = ek
                                        best_ts = ts
                            if best_k is not None:
                                return best_k
                        inc_base, inc_yr = _cinema_work_base_and_year(inc)
                        if inc_base:
                            best_k = None
                            best_ts = -1.0
                            for ek, ed in merged_by_key.items():
                                e_base, e_yr = _cinema_work_base_and_year(ed)
                                if e_base and e_base == inc_base and _cinema_years_within_one(inc_yr, e_yr):
                                    ts = float(ed.get("updated_at") or 0.0)
                                    if best_k is None or ts > best_ts:
                                        best_k = ek
                                        best_ts = ts
                            if best_k is not None:
                                return best_k
                        return None

                    dirty_keys: set[str] = set()
                    for row in hist_rows:
                        if not isinstance(row, dict) or not row.get("item_key"):
                            continue
                        match_key = _find_work_match(row)
                        if match_key is None:
                            new_key = str(row["item_key"]).strip()
                            merged_by_key[new_key] = {c: row.get(c) for c in hist_cols}
                            dirty_keys.add(new_key)
                            count += 1
                            continue
                        existing = merged_by_key[match_key]
                        inc_ts = float(row.get("updated_at") or 0.0)
                        ext_ts = float(existing.get("updated_at") or 0.0)
                        if inc_ts >= ext_ts:
                            updated_rec = dict(existing)
                            for tf in ("title", "source_id", "vod_id", "route_name", "episode_name", "episode_url"):
                                val = str(row.get(tf) or "").strip()
                                if val:
                                    updated_rec[tf] = val
                            for pf in ("poster_url", "detail_url"):
                                val = str(row.get(pf) or "").strip()
                                if val:
                                    updated_rec[pf] = val
                            updated_rec["episode_index"] = int(row.get("episode_index") or 0)
                            updated_rec["position_ms"] = int(row.get("position_ms") or 0)
                            updated_rec["duration_ms"] = int(row.get("duration_ms") or 0)
                            updated_rec["updated_at"] = inc_ts
                            merged_by_key[match_key] = updated_rec
                            dirty_keys.add(match_key)
                        else:
                            backfilled = False
                            for pf in ("poster_url", "detail_url"):
                                if not str(existing.get(pf) or "").strip():
                                    val = str(row.get(pf) or "").strip()
                                    if val:
                                        existing[pf] = val
                                        backfilled = True
                            if backfilled:
                                dirty_keys.add(match_key)
                        count += 1

                    placeholders = ", ".join("?" for _ in hist_cols)
                    sql = f"INSERT OR REPLACE INTO watch_history ({', '.join(hist_cols)}) VALUES ({placeholders})"
                    for dk in dirty_keys:
                        rec_d = merged_by_key[dk]
                        cur = conn.execute(sql, [rec_d.get(c) for c in hist_cols])
                        cur.close()

                # 2. watchlist & series_prefs
                for table, cols in _CINEMA_TABLES.items():
                    if table == "watch_history":
                        continue
                    rows = normalized.get(table)
                    if not isinstance(rows, list) or not rows:
                        continue
                    placeholders = ", ".join("?" for _ in cols)
                    sql = f"INSERT OR REPLACE INTO {table} ({', '.join(cols)}) VALUES ({placeholders})"
                    for row in rows:
                        if not isinstance(row, dict) or not row.get("item_key"):
                            continue
                        vals = [row.get(c) for c in cols]
                        cur = conn.execute(sql, vals)
                        cur.close()
                        count += 1
            return count

        run_locked = getattr(store, "_run_locked", None)
        count = int(run_locked(_op)) if callable(run_locked) else _op(store._connect())
    finally:
        store.close()

    _finalize_staged_sqlite_db(staged_db)
    return count, _StagedTarget(kind="db", dst=target_db, stage_path=staged_db, section=_CINEMA_STATE_VIRTUAL)


def _import_cinema_state(root: Path, data: dict) -> int:
    if not isinstance(data, dict):
        return 0

    def _stage(stage_dir: Path) -> tuple[int, list[_StagedTarget]]:
        cnt, st = _stage_cinema_state(root, stage_dir, data)
        return cnt, ([st] if st is not None else [])

    return _run_staged_import(root, "影院配置目录", _stage)


def _sanitize_playlist_dict(raw: dict) -> dict | None:
    if not isinstance(raw, dict):
        return None
    cleaned: dict[str, Any] = {}
    for k, v in raw.items():
        ks = str(k or "").strip()
        kl = ks.lower()
        if not ks or kl in _LOCAL_AUDIO_PATH_KEYS or kl in _EPHEMERAL_MEDIA_KEYS or _is_sensitive_key_name(kl):
            continue
        if kl in ("tracks", "items", "songs") and (v is None or isinstance(v, list)):
            cleaned[ks] = [] if v is None else [_normalize_music_track_entry(t) for t in v if isinstance(t, dict)]
        elif kl in ("cover_url", "cover", "pic_url", "pic") and isinstance(v, str) and v.strip():
            safe_u = _unwrap_web_proxy_image_url(v)
            if safe_u:
                cleaned["cover_url"] = safe_u
        elif kl == "source" and isinstance(v, str):
            norm_s = _normalize_music_provider_code(v)
            if norm_s:
                cleaned[ks] = norm_s
        elif kl in ("created_at", "updated_at", "added_at") and v is not None:
            cleaned[ks] = _normalize_timestamp_sec(v, default=0.0)
        else:
            cleaned[ks] = copy.deepcopy(v)
    return cleaned if cleaned else None


class _ReadOnlyTasteStoreBridge:
    """Thin read-only adapter allowing TasteProfileStore.export_anonymized_summary() over an open mode=ro snapshot."""

    def __init__(self, conn: sqlite3.Connection, db_path: Path) -> None:
        self._conn = conn
        self.db_path = db_path

    def _run_locked(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        return fn(self._conn)


def _sanitize_hifi_audio_prefs_backup(data: Any, *, strict: bool = False) -> dict[str, Any]:
    """Validate and normalize HiFi audio prefs into a device-ID-free anonymized backup dict."""
    from .music_playback import HIFI_PREFS_SCHEMA_VERSION, HiFiAudioPrefs

    if not isinstance(data, dict):
        raise ValueError(f"{_HIFI_AUDIO_PREFS_VIRTUAL} 格式无效：必须是 JSON 对象")
    if strict and "schema_version" in data:
        ver = data["schema_version"]
        if isinstance(ver, bool) or not isinstance(ver, int) or ver < 1 or ver > HIFI_PREFS_SCHEMA_VERSION:
            raise ValueError(f"{_HIFI_AUDIO_PREFS_VIRTUAL} schema_version 无效: {ver!r}")
    return HiFiAudioPrefs.from_dict(data).to_anonymized_backup_dict()


def _export_hifi_audio_prefs(root: Path, *, include_sensitive: bool = False) -> dict[str, Any] | None:
    """Export anonymized HiFi audio preferences (always strips preferred_device_id and hardware labels)."""
    _ = include_sensitive  # Hardware device IDs/labels are NEVER exported even when include_sensitive=True.
    _reject_reparse_path(root, context="HiFi 音频配置目录")
    prefs_path = root / HIFI_AUDIO_PREFS_FILENAME
    if not _is_safe_regular_file(prefs_path):
        return None
    raw = _read_json(prefs_path)
    if not isinstance(raw, dict):
        return None
    return _sanitize_hifi_audio_prefs_backup(raw, strict=False)


def _stage_hifi_audio_prefs(root: Path, stage_dir: Path, data: dict[str, Any]) -> tuple[int, _StagedTarget]:
    """Stage restored HiFi audio prefs while preserving the target machine's local preferred_device_id."""
    from .music_playback import HiFiAudioPrefs, load_hifi_audio_prefs

    _reject_reparse_path(root, context="HiFi 音频配置目录")
    target_path = _reject_reparse_path(root / HIFI_AUDIO_PREFS_FILENAME, context="HiFi 音频偏好文件")
    sanitized = _sanitize_hifi_audio_prefs_backup(data, strict=True)

    local_device_id = ""
    if _is_safe_regular_file(target_path):
        local_device_id = load_hifi_audio_prefs(target_path).preferred_device_id

    restored_prefs = HiFiAudioPrefs.from_dict(sanitized)
    restored_prefs.preferred_device_id = local_device_id

    st_path = stage_dir / "hifi_audio_prefs.staged.json"
    _stage_json_payload(st_path, restored_prefs.to_dict())
    return (
        len(sanitized),
        _StagedTarget(kind="json", dst=target_path, stage_path=st_path, section=_HIFI_AUDIO_PREFS_VIRTUAL),
    )


def _import_hifi_audio_prefs(root: Path, data: dict[str, Any]) -> int:
    if not isinstance(data, dict):
        return 0

    def _stage(stage_dir: Path) -> tuple[int, list[_StagedTarget]]:
        cnt, st = _stage_hifi_audio_prefs(root, stage_dir, data)
        return cnt, [st]

    return _run_staged_import(root, "HiFi 音频配置目录", _stage)


def _sanitize_music_taste_summary(data: Any, *, strict: bool = False) -> dict[str, Any]:
    """Validate and rebuild a strictly anonymized music taste summary (zero paths, queries, or titles)."""
    from .music_taste_profile import (
        ACOUSTIC_DIM_NAMES,
        BANDIT_PRIOR_ALPHA,
        BANDIT_PRIOR_BETA,
        DEFAULT_ACOUSTIC_PROFILE,
        TASTE_SUMMARY_SCHEMA,
        VALID_GENRE_IDS,
    )

    if not isinstance(data, dict):
        raise ValueError(f"{_MUSIC_TASTE_SUMMARY_VIRTUAL} 格式无效：必须是 JSON 对象")
    schema_val = str(data.get("schema") or "").strip()
    if schema_val != TASTE_SUMMARY_SCHEMA:
        if strict:
            raise ValueError(f"{_MUSIC_TASTE_SUMMARY_VIRTUAL} schema 无效: {schema_val!r}")
        schema_val = TASTE_SUMMARY_SCHEMA

    raw_weights = data.get("genre_weights")
    if raw_weights is not None and not isinstance(raw_weights, dict):
        if strict:
            raise ValueError(f"{_MUSIC_TASTE_SUMMARY_VIRTUAL} genre_weights 必须是对象")
        raw_weights = {}
    clean_weights: dict[str, float] = {}
    for raw_gid, raw_val in sorted((raw_weights or {}).items(), key=lambda kv: str(kv[0])):
        gid = str(raw_gid or "").strip().lower()
        if gid not in VALID_GENRE_IDS or isinstance(raw_val, bool):
            continue
        try:
            fval = float(raw_val)
        except (TypeError, ValueError):
            continue
        if math.isfinite(fval):
            clean_weights[gid] = round(max(-1.0, min(1.0, fval)), 4)

    raw_bandit = data.get("bandit_stats")
    if raw_bandit is not None and not isinstance(raw_bandit, dict):
        if strict:
            raise ValueError(f"{_MUSIC_TASTE_SUMMARY_VIRTUAL} bandit_stats 必须是对象")
        raw_bandit = {}
    clean_bandit: dict[str, dict[str, float | int]] = {}
    for raw_gid, raw_stat in sorted((raw_bandit or {}).items(), key=lambda kv: str(kv[0])):
        gid = str(raw_gid or "").strip().lower()
        if gid not in VALID_GENRE_IDS or not isinstance(raw_stat, dict):
            continue
        raw_a = raw_stat.get("alpha", BANDIT_PRIOR_ALPHA)
        raw_b = raw_stat.get("beta", BANDIT_PRIOR_BETA)
        raw_e = raw_stat.get("exposures", 0)
        if isinstance(raw_a, bool) or isinstance(raw_b, bool) or isinstance(raw_e, bool):
            continue
        try:
            alpha = float(raw_a)
            beta = float(raw_b)
            exposures = int(raw_e)
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(alpha) and math.isfinite(beta)):
            continue
        clean_bandit[gid] = {
            "alpha": round(max(0.5, min(10_000.0, alpha)), 4),
            "beta": round(max(0.5, min(10_000.0, beta)), 4),
            "exposures": max(0, min(1_000_000, exposures)),
        }

    raw_vec = data.get("acoustic_vector")
    if raw_vec is not None and not isinstance(raw_vec, (list, tuple)):
        if strict:
            raise ValueError(f"{_MUSIC_TASTE_SUMMARY_VIRTUAL} acoustic_vector 必须是数组")
        raw_vec = None
    dim_count = len(ACOUSTIC_DIM_NAMES)
    if isinstance(raw_vec, (list, tuple)) and len(raw_vec) == dim_count:
        clean_vec: list[float] = []
        for idx, item in enumerate(raw_vec):
            if isinstance(item, bool):
                clean_vec.append(round(float(DEFAULT_ACOUSTIC_PROFILE[idx]), 4))
                continue
            try:
                fval = float(item)
            except (TypeError, ValueError):
                fval = float(DEFAULT_ACOUSTIC_PROFILE[idx])
            if not math.isfinite(fval):
                fval = float(DEFAULT_ACOUSTIC_PROFILE[idx])
            clean_vec.append(round(max(0.0, min(1.0, fval)), 4))
    else:
        clean_vec = [round(float(v), 4) for v in DEFAULT_ACOUSTIC_PROFILE]

    raw_ev = data.get("event_count", 0)
    if isinstance(raw_ev, bool):
        event_count = 0
    else:
        try:
            event_count = max(0, int(raw_ev or 0))
        except (TypeError, ValueError):
            event_count = 0

    raw_cold = data.get("cold_start")
    cold_start = raw_cold if isinstance(raw_cold, bool) else (event_count == 0)

    return {
        "schema": schema_val,
        "genre_weights": clean_weights,
        "bandit_stats": clean_bandit,
        "acoustic_vector": clean_vec,
        "acoustic_dims": list(ACOUSTIC_DIM_NAMES),
        "event_count": event_count,
        "cold_start": cold_start,
    }


def _count_music_taste_summary_items(data: dict[str, Any]) -> int:
    bandit = data.get("bandit_stats")
    if isinstance(bandit, dict) and bandit:
        return len(bandit)
    weights = data.get("genre_weights")
    if isinstance(weights, dict) and weights:
        return len(weights)
    vec = data.get("acoustic_vector")
    return 1 if isinstance(vec, list) and len(vec) == 8 else 0


def _export_taste_summary_from_conn(
    conn: sqlite3.Connection,
    db_path: Path,
    *,
    tables: set[str],
    now_ts: float | None = None,
) -> dict[str, Any] | None:
    required_tables = {"music_taste_events", "music_genre_bandit_stats", "music_disliked_entities"}
    if not required_tables.issubset(tables):
        return None
    from .music_taste_profile import TasteProfileStore

    taste = object.__new__(TasteProfileStore)
    taste._library_store = _ReadOnlyTasteStoreBridge(conn, db_path)  # type: ignore[assignment]
    taste._owns_library_store = False
    taste.db_path = db_path
    taste._closed = False
    try:
        raw_summary = taste.export_anonymized_summary(now_ts=now_ts)
    except (sqlite3.Error, RuntimeError, ValueError):
        return None
    finally:
        taste._closed = True
        taste._library_store = None

    if (
        not raw_summary.get("event_count")
        and not raw_summary.get("bandit_stats")
        and not raw_summary.get("genre_weights")
    ):
        return None
    return _sanitize_music_taste_summary(raw_summary, strict=False)


def _export_music_db_snapshots(
    root: Path,
    *,
    include_sensitive: bool = False,
    now_ts: float | None = None,
) -> tuple[dict | None, dict | None]:
    """Snapshot music_library_state & anonymized music_taste_summary in a single read-only SQLite transaction."""
    _reject_reparse_path(root, context="音乐配置目录")
    db_path = root / MUSIC_LIBRARY_DB_FILENAME
    favorites: list[dict[str, Any]] = []
    prefs: dict[str, str] = {}
    playlists: list[dict[str, Any]] = []
    taste_summary: dict[str, Any] | None = None

    if _is_safe_regular_file(db_path):
        try:
            with _readonly_sqlite_snapshot(db_path) as conn:
                try:
                    fav_rows = _sql_exec_close(
                        conn,
                        "SELECT track_id, payload_json, favorited_at FROM music_favorites "
                        "ORDER BY favorited_at DESC, track_id ASC",
                    )
                except sqlite3.Error:
                    fav_rows = []
                for r in fav_rows:
                    tid = str(r["track_id"] or "").strip()
                    if not tid:
                        continue
                    try:
                        payload = json.loads(str(r["payload_json"] or "{}"))
                    except Exception:
                        payload = {}
                    if not isinstance(payload, dict):
                        payload = {}
                    clean_payload = copy.deepcopy(payload) if include_sensitive else _redact_music_track_dict(payload)
                    # Always exclude raw local audio paths even if include_sensitive=True
                    for lk in _LOCAL_AUDIO_PATH_KEYS:
                        clean_payload.pop(lk, None)
                    clean_payload["track_id"] = tid
                    favorites.append(
                        {
                            "track_id": tid,
                            "favorited_at": float(r["favorited_at"] or 0.0),
                            "payload": clean_payload,
                        }
                    )

                try:
                    tables = {
                        str(row["name"])
                        for row in _sql_exec_close(conn, "SELECT name FROM sqlite_master WHERE type='table'")
                    }
                except sqlite3.Error:
                    tables = set()

                seen_pl_ids: set[str] = set()
                # Authoritative SQLite user_playlists JOIN user_playlist_tracks (ORDER BY position ASC)
                if "user_playlists" in tables:
                    if "user_playlist_tracks" in tables:
                        try:
                            joined_rows = _sql_exec_close(
                                conn,
                                "SELECT p.id AS pl_id, p.name AS pl_name, p.created_at AS pl_created_at, "
                                "p.updated_at AS pl_updated_at, t.position AS tr_position, "
                                "t.track_id AS tr_track_id, t.payload_json AS tr_payload_json, "
                                "t.added_at AS tr_added_at "
                                "FROM user_playlists p "
                                "LEFT JOIN user_playlist_tracks t ON t.playlist_id = p.id "
                                "ORDER BY p.updated_at DESC, p.created_at DESC, p.id ASC, "
                                "t.position ASC, t.added_at ASC",
                            )
                        except sqlite3.Error:
                            joined_rows = []
                        grouped: dict[str, dict[str, Any]] = {}
                        order_ids: list[str] = []
                        for jr in joined_rows:
                            pid = str(jr["pl_id"] or "").strip()
                            if not pid:
                                continue
                            pl_entry = grouped.get(pid)
                            if pl_entry is None:
                                pl_entry = {
                                    "id": pid,
                                    "name": str(jr["pl_name"] or ""),
                                    "created_at": float(jr["pl_created_at"] or 0.0),
                                    "updated_at": float(jr["pl_updated_at"] or 0.0),
                                    "tracks": [],
                                }
                                grouped[pid] = pl_entry
                                order_ids.append(pid)
                            tr_id = jr["tr_track_id"]
                            if tr_id is not None and str(tr_id).strip():
                                tr_id_s = str(tr_id).strip()
                                try:
                                    tr_payload = json.loads(str(jr["tr_payload_json"] or "{}"))
                                except Exception:
                                    tr_payload = {}
                                if not isinstance(tr_payload, dict):
                                    tr_payload = {}
                                clean_tr = (
                                    copy.deepcopy(tr_payload)
                                    if include_sensitive
                                    else _redact_music_track_dict(tr_payload)
                                )
                                for lk in _LOCAL_AUDIO_PATH_KEYS:
                                    clean_tr.pop(lk, None)
                                clean_tr["track_id"] = tr_id_s
                                if jr["tr_added_at"] is not None and "added_at" not in clean_tr:
                                    clean_tr["added_at"] = float(jr["tr_added_at"] or 0.0)
                                pl_entry["tracks"].append(clean_tr)
                        for pid in order_ids:
                            sp = _sanitize_playlist_dict(grouped[pid])
                            if sp is not None:
                                playlists.append(sp)
                                seen_pl_ids.add(pid)
                    else:
                        try:
                            pl_rows = _sql_exec_close(conn, "SELECT * FROM user_playlists")
                        except sqlite3.Error:
                            pl_rows = []
                        for pr in pl_rows:
                            row_dict = {k: pr[k] for k in pr.keys()}
                            sp = _sanitize_playlist_dict(row_dict)
                            if sp is not None:
                                playlists.append(sp)
                                pid = str(sp.get("id") or sp.get("playlist_id") or "").strip()
                                if pid:
                                    seen_pl_ids.add(pid)

                if "music_playlists" in tables:
                    try:
                        pl_rows = _sql_exec_close(conn, "SELECT * FROM music_playlists")
                    except sqlite3.Error:
                        pl_rows = []
                    for pr in pl_rows:
                        row_dict = {k: pr[k] for k in pr.keys()}
                        if isinstance(row_dict.get("payload_json"), str):
                            try:
                                parsed = json.loads(row_dict["payload_json"])
                                if isinstance(parsed, dict):
                                    row_dict = parsed
                            except Exception:
                                pass
                        sp = _sanitize_playlist_dict(row_dict)
                        if sp is not None:
                            pid = str(sp.get("id") or sp.get("playlist_id") or "").strip()
                            if not pid or pid not in seen_pl_ids:
                                playlists.append(sp)
                                if pid:
                                    seen_pl_ids.add(pid)

                try:
                    pref_rows = _sql_exec_close(conn, "SELECT key, value FROM music_prefs ORDER BY key ASC")
                except sqlite3.Error:
                    pref_rows = []
                raw_pref_map: dict[str, str] = {}
                for r in pref_rows:
                    pk = str(r["key"] or "").strip()
                    pv = str(r["value"] or "")
                    if not pk or _is_sensitive_key_name(pk):
                        continue
                    raw_pref_map[pk] = pv

                has_playlists_migration_marker = any(
                    mk in raw_pref_map for mk in _PLAYLISTS_MIGRATION_MARKER_KEYS
                )
                allow_legacy_playlist_pref_fallback = (
                    not playlists and not has_playlists_migration_marker
                )

                for pk, pv in raw_pref_map.items():
                    if pk in _PLAYLISTS_MIGRATION_MARKER_KEYS:
                        continue
                    if pk in _LEGACY_PLAYLISTS_PREF_KEYS:
                        if allow_legacy_playlist_pref_fallback:
                            try:
                                pl_list = json.loads(pv)
                                if isinstance(pl_list, list):
                                    for pl in pl_list:
                                        sp = _sanitize_playlist_dict(pl) if isinstance(pl, dict) else None
                                        if sp is not None:
                                            pid = str(sp.get("id") or sp.get("playlist_id") or "").strip()
                                            if pid and pid in seen_pl_ids:
                                                continue
                                            playlists.append(sp)
                                            if pid:
                                                seen_pl_ids.add(pid)
                            except Exception:
                                pass
                        continue
                    prefs[pk] = pv

                taste_summary = _export_taste_summary_from_conn(conn, db_path, tables=tables, now_ts=now_ts)
        except sqlite3.Error:
            pass

    # Also mirror user playlist favorites from music_playlist_favorites.json if present so
    # music_library_state.json is a self-contained snapshot of favorites + user playlists.
    pf_data = _read_json(root / "music_playlist_favorites.json")
    if isinstance(pf_data, dict) and isinstance(pf_data.get("favorites"), list):
        existing_keys = {
            f"{p.get('source', '')}:{p.get('kind', '')}:{p.get('playlist_id', p.get('id', ''))}"
            for p in playlists
        }
        for row in pf_data["favorites"]:
            sp = _sanitize_playlist_dict(row) if isinstance(row, dict) else None
            if sp is None:
                continue
            pkey = f"{sp.get('source', '')}:{sp.get('kind', '')}:{sp.get('playlist_id', sp.get('id', ''))}"
            if pkey not in existing_keys:
                existing_keys.add(pkey)
                playlists.append(sp)

    music_state: dict | None
    if not favorites and not playlists and not prefs:
        music_state = None
    else:
        music_state = {
            "schema": 1,
            "prefs": prefs,
            "favorites": favorites,
            "playlists": playlists,
        }
    return music_state, taste_summary


def _export_music_library_state(root: Path, *, include_sensitive: bool = False) -> dict | None:
    """Snapshot favorites, user playlists & quality prefs from MusicLibraryStore (excluding local raw audio files)."""
    music_state, _taste_summary = _export_music_db_snapshots(root, include_sensitive=include_sensitive)
    return music_state


def _export_music_taste_summary(
    root: Path,
    *,
    include_sensitive: bool = False,
    now_ts: float | None = None,
) -> dict[str, Any] | None:
    """Snapshot strictly anonymized music taste summary (genre weights, bandit posteriors, acoustic vector)."""
    _ = include_sensitive  # Taste summaries are always strictly anonymized.
    _music_state, taste_summary = _export_music_db_snapshots(root, include_sensitive=False, now_ts=now_ts)
    return taste_summary


def _stage_music_taste_summary(
    root: Path,
    stage_dir: Path,
    data: dict[str, Any],
    *,
    existing_staged_db: Path | None = None,
) -> tuple[int, _StagedTarget | None]:
    """Non-destructively stage anonymized taste bandit posteriors into music_library.db."""
    if not isinstance(data, dict):
        return 0, None
    from .music_taste_profile import TasteProfileStore

    _reject_reparse_path(root, context="音乐配置目录")
    target_db = _reject_reparse_path(root / MUSIC_LIBRARY_DB_FILENAME, context="音乐状态数据库")
    sanitized = _sanitize_music_taste_summary(data, strict=True)

    if existing_staged_db is not None:
        staged_db = existing_staged_db
        staged_target: _StagedTarget | None = None
    else:
        db_stage_dir = stage_dir / "music_taste"
        db_stage_dir.mkdir(parents=True, exist_ok=True)
        staged_db = db_stage_dir / MUSIC_LIBRARY_DB_FILENAME
        _seed_staged_db_from_existing(target_db, staged_db)
        staged_target = _StagedTarget(
            kind="db",
            dst=target_db,
            stage_path=staged_db,
            section=_MUSIC_TASTE_SUMMARY_VIRTUAL,
        )

    taste = TasteProfileStore(staged_db)
    try:
        if not taste.import_anonymized_summary(sanitized):
            raise ValueError(f"{_MUSIC_TASTE_SUMMARY_VIRTUAL} 恢复失败：格式无效")
    finally:
        taste.close()

    _finalize_staged_sqlite_db(staged_db)
    return _count_music_taste_summary_items(sanitized), staged_target


def _import_music_taste_summary(root: Path, data: dict[str, Any]) -> int:
    if not isinstance(data, dict):
        return 0

    def _stage(stage_dir: Path) -> tuple[int, list[_StagedTarget]]:
        cnt, st = _stage_music_taste_summary(root, stage_dir, data)
        return cnt, ([st] if st is not None else [])

    return _run_staged_import(root, "音乐配置目录", _stage)


def _stage_music_library_state(
    root: Path,
    stage_dir: Path,
    data: dict,
    *,
    has_separate_playlist_file: bool = False,
) -> tuple[int, list[_StagedTarget]]:
    if not isinstance(data, dict):
        return 0, []
    from .music_favorites import SCHEMA as _PF_SCHEMA
    from .music_library_store import MusicLibraryStore

    fav_rows = data.get("favorites")
    pl_rows = data.get("playlists")
    prefs_map = data.get("prefs")
    now = time.time()

    restored_favs = 0
    restored_playlists = 0
    restored_prefs = 0

    custom_playlists: list[dict[str, Any]] = []
    pf_compatible: list[dict[str, Any]] = []

    if isinstance(pl_rows, list):
        for raw_pl in pl_rows:
            sp = _sanitize_playlist_dict(raw_pl) if isinstance(raw_pl, dict) else None
            if sp is None:
                continue
            if (
                sp.get("source") in ("wy", "tx")
                and sp.get("kind") in ("playlist", "album")
                and sp.get("playlist_id")
                and not isinstance(sp.get("tracks"), list)
            ):
                pf_compatible.append(sp)
            else:
                custom_playlists.append(sp)
            restored_playlists += 1

    _reject_reparse_path(root, context="音乐配置目录")
    target_db = _reject_reparse_path(root / MUSIC_LIBRARY_DB_FILENAME, context="音乐状态数据库")
    db_stage_dir = stage_dir / "music"
    db_stage_dir.mkdir(parents=True, exist_ok=True)
    staged_db = db_stage_dir / MUSIC_LIBRARY_DB_FILENAME
    _seed_staged_db_from_existing(target_db, staged_db)

    store = MusicLibraryStore(staged_db)
    try:

        def _op(conn: sqlite3.Connection) -> tuple[int, int]:
            op_prefs = 0
            op_favs = 0
            try:
                with conn:
                    if isinstance(prefs_map, dict):
                        for pk, pv in prefs_map.items():
                            ks = str(pk or "").strip()
                            if (
                                not ks
                                or _is_sensitive_key_name(ks)
                                or ks in _LEGACY_PLAYLISTS_PREF_KEYS
                                or ks in _PLAYLISTS_MIGRATION_MARKER_KEYS
                            ):
                                continue
                            cur = conn.execute(
                                "INSERT OR REPLACE INTO music_prefs(key, value, updated_at) VALUES (?, ?, ?)",
                                (ks, str(pv), now),
                            )
                            cur.close()
                            op_prefs += 1
                    if custom_playlists or isinstance(pl_rows, list):
                        cur_purge = conn.execute(
                            "DELETE FROM music_prefs WHERE key IN (?, ?, ?)",
                            (_USER_PLAYLISTS_PREF_KEY, "user_playlists", "playlists"),
                        )
                        cur_purge.close()
                        cur_mark = conn.execute(
                            "INSERT OR REPLACE INTO music_prefs(key, value, updated_at) VALUES (?, '1', ?)",
                            (_USER_PLAYLISTS_MIGRATED_PREF_KEY, now),
                        )
                        cur_mark.close()
                    if custom_playlists:
                        for pl in custom_playlists:
                            pid = str(pl.get("id") or pl.get("playlist_id") or "").strip()
                            pname = str(pl.get("name") or pl.get("title") or pid).strip()[:120]
                            if not pid and pname:
                                pid = "pl_" + hashlib.sha1(pname.encode("utf-8", errors="ignore")).hexdigest()[:12]
                            if not pid:
                                continue
                            if not pname:
                                pname = pid
                            raw_created = (
                                pl.get("created_at") if pl.get("created_at") is not None else pl.get("createdAt")
                            )
                            raw_updated = (
                                pl.get("updated_at") if pl.get("updated_at") is not None else pl.get("updatedAt")
                            )
                            has_explicit_ts = raw_updated is not None or raw_created is not None
                            inc_created = (
                                _normalize_timestamp_sec(raw_created, default=0.0)
                                if raw_created is not None
                                else now
                            )
                            inc_updated = (
                                _normalize_timestamp_sec(raw_updated, default=0.0)
                                if raw_updated is not None
                                else inc_created
                            )
                            ex_cur = conn.execute(
                                "SELECT created_at, updated_at FROM user_playlists WHERE id = ?",
                                (pid,),
                            )
                            try:
                                existing_pl = ex_cur.fetchone()
                            finally:
                                ex_cur.close()
                            if existing_pl is not None:
                                ex_ts = float(existing_pl["updated_at"] or existing_pl["created_at"] or 0.0)
                                cmp_ts = inc_updated if has_explicit_ts else now
                                if cmp_ts < ex_ts:
                                    continue
                                ex_created = float(existing_pl["created_at"] or 0.0)
                                if ex_created > 0.0 and (inc_created <= 0.0 or ex_created < inc_created):
                                    inc_created = ex_created
                            pl_created = inc_created if inc_created > 0.0 else now
                            pl_updated = inc_updated if inc_updated > 0.0 else pl_created
                            cur = conn.execute(
                                "INSERT OR REPLACE INTO user_playlists(id, name, created_at, updated_at) "
                                "VALUES (?, ?, ?, ?)",
                                (pid, pname, pl_created, pl_updated),
                            )
                            cur.close()
                            raw_tracks = pl.get("tracks")
                            if not isinstance(raw_tracks, list):
                                raw_tracks = (
                                    pl.get("items")
                                    if isinstance(pl.get("items"), list)
                                    else pl.get("songs")
                                )
                            if isinstance(raw_tracks, list):
                                cur_del = conn.execute(
                                    "DELETE FROM user_playlist_tracks WHERE playlist_id = ?",
                                    (pid,),
                                )
                                cur_del.close()
                                for t_idx, raw_t in enumerate(raw_tracks):
                                    if not isinstance(raw_t, dict) or _is_welfare_or_private_web_record(raw_t):
                                        continue
                                    clean_t = _normalize_music_track_entry(raw_t)
                                    t_id = str(clean_t.get("track_id") or "").strip()
                                    if not t_id:
                                        t_id = MusicLibraryStore._resolve_track_id(clean_t)
                                    if not t_id:
                                        continue
                                    clean_t["track_id"] = t_id
                                    raw_pos = raw_t.get("position")
                                    pos = (
                                        int(raw_pos)
                                        if isinstance(raw_pos, int) and not isinstance(raw_pos, bool) and raw_pos >= 0
                                        else t_idx
                                    )
                                    t_added = _normalize_timestamp_sec(
                                        raw_t.get("added_at")
                                        if raw_t.get("added_at") is not None
                                        else clean_t.get("added_at"),
                                        default=pl_updated,
                                    )
                                    if t_added <= 0.0:
                                        t_added = pl_updated
                                    cur = conn.execute(
                                        "INSERT OR REPLACE INTO user_playlist_tracks"
                                        "(playlist_id, position, track_id, payload_json, added_at) "
                                        "VALUES (?, ?, ?, ?, ?)",
                                        (pid, pos, t_id, json.dumps(clean_t, ensure_ascii=False), t_added),
                                    )
                                    cur.close()
                    if isinstance(fav_rows, list):
                        for idx, entry in enumerate(fav_rows):
                            if not isinstance(entry, dict) or _is_welfare_or_private_web_record(entry):
                                continue
                            raw_payload = entry.get("payload") if isinstance(entry.get("payload"), dict) else entry
                            clean_payload = _normalize_music_track_entry(raw_payload)
                            tid = _normalize_music_track_id(
                                entry.get("track_id")
                                or clean_payload.get("track_id")
                                or clean_payload.get("id")
                                or entry.get("id")
                                or "",
                                source=str(clean_payload.get("source") or entry.get("source") or ""),
                                rid=str(clean_payload.get("rid") or entry.get("rid") or ""),
                            )
                            if not tid:
                                tid = MusicLibraryStore._resolve_track_id(clean_payload)
                            if not tid:
                                continue
                            clean_payload["track_id"] = tid
                            raw_fav_ts = (
                                entry.get("favorited_at")
                                if entry.get("favorited_at") is not None
                                else (
                                    entry.get("added_at")
                                    if entry.get("added_at") is not None
                                    else raw_payload.get("added_at")
                                )
                            )
                            fav_ts = _normalize_timestamp_sec(raw_fav_ts, default=now - idx * 0.001)
                            if fav_ts <= 0.0:
                                fav_ts = now - idx * 0.001
                            cur = conn.execute(
                                "INSERT OR REPLACE INTO music_favorites(track_id, payload_json, favorited_at) VALUES (?, ?, ?)",
                                (tid, json.dumps(clean_payload, ensure_ascii=False), fav_ts),
                            )
                            cur.close()
                            op_favs += 1
            except BaseException:
                if conn.in_transaction:
                    try:
                        conn.rollback()
                    except sqlite3.Error:
                        pass
                raise
            return op_prefs, op_favs

        run_locked = getattr(store, "_run_locked", None)
        if callable(run_locked):
            restored_prefs, restored_favs = run_locked(_op)
        else:
            with store._lock:
                restored_prefs, restored_favs = _op(store._conn)
    finally:
        store.close()

    _finalize_staged_sqlite_db(staged_db)
    staged_items: list[_StagedTarget] = [
        _StagedTarget(kind="db", dst=target_db, stage_path=staged_db, section=_MUSIC_LIBRARY_STATE_VIRTUAL)
    ]

    if pf_compatible and not has_separate_playlist_file:
        pf_path = _reject_reparse_path(root / "music_playlist_favorites.json", context="歌单收藏文件")
        existing = _read_json(pf_path)
        merged_list: list[dict[str, Any]] = []
        seen_pf: set[str] = set()
        if isinstance(existing, dict) and isinstance(existing.get("favorites"), list):
            for r in existing["favorites"]:
                if isinstance(r, dict):
                    k = f"{r.get('source', '')}:{r.get('kind', '')}:{r.get('playlist_id', '')}"
                    if k not in seen_pf:
                        seen_pf.add(k)
                        merged_list.append(r)
        for r in pf_compatible:
            k = f"{r.get('source', '')}:{r.get('kind', '')}:{r.get('playlist_id', '')}"
            if k not in seen_pf:
                seen_pf.add(k)
                merged_list.append(r)
        staged_pf = stage_dir / "music_playlist_favorites.staged.json"
        _stage_json_payload(staged_pf, {"schema": _PF_SCHEMA, "favorites": merged_list})
        staged_items.append(_StagedTarget(kind="json", dst=pf_path, stage_path=staged_pf, section=_MUSIC_LIBRARY_STATE_VIRTUAL))

    total = restored_favs + restored_playlists
    return (total if total > 0 else restored_prefs), staged_items


def _import_music_library_state(root: Path, data: dict, *, has_separate_playlist_file: bool = False) -> int:
    if not isinstance(data, dict):
        return 0
    return _run_staged_import(
        root,
        "音乐配置目录",
        lambda stage_dir: _stage_music_library_state(
            root,
            stage_dir,
            data,
            has_separate_playlist_file=has_separate_playlist_file,
        ),
    )


def _export_ebook_library_state(root: Path, *, include_sensitive: bool = False) -> dict | None:
    """Snapshot reading progress, bookmarks, annotations, books metadata, prefs & custom ebook sources."""
    _reject_reparse_path(root, context="电子书配置目录")
    db_path = root / EBOOK_LIBRARY_DB_FILENAME

    tables_data: dict[str, list[dict[str, Any]]] = {tbl: [] for tbl in _EBOOK_TABLES}
    reader_prefs: dict[str, str] = {}

    if _is_safe_regular_file(db_path):
        try:
            with _readonly_sqlite_snapshot(db_path) as conn:
                ebook_orders: dict[str, str] = {
                    "books": "book_id ASC",
                    "reading_progress": "book_id ASC",
                    "bookmarks": "bookmark_id ASC",
                    "annotations": "annotation_id ASC",
                    "collections": "sort_order ASC, collection_id ASC",
                    "book_collection_map": "collection_id ASC, book_id ASC",
                }
                for table, cols in _EBOOK_TABLES.items():
                    try:
                        avail_cols = {
                            str(r["name"])
                            for r in _sql_exec_close(conn, f"PRAGMA table_info({table})")
                        }
                    except sqlite3.Error:
                        avail_cols = set()
                    sel_cols = [c for c in cols if c in avail_cols]
                    if not sel_cols:
                        continue
                    ord_by = ebook_orders.get(table, "")
                    ord_sql = f" ORDER BY {ord_by}" if ord_by and all(
                        tok.split()[0] in avail_cols for tok in ord_by.split(",")
                    ) else ""
                    try:
                        rows = _sql_exec_close(conn, f"SELECT {', '.join(sel_cols)} FROM {table}{ord_sql}")
                    except sqlite3.Error:
                        rows = []
                    items: list[dict[str, Any]] = []
                    for row in rows:
                        rec: dict[str, Any] = {c: row[c] for c in sel_cols}
                        if table == "books":
                            for pk in ("file_path", "cover_path"):
                                if isinstance(rec.get(pk), str) and rec[pk]:
                                    rec[pk] = _strip_user_profile_path(rec[pk], root=root)
                            if not include_sensitive:
                                for uk in ("cover_url", "source_url"):
                                    if isinstance(rec.get(uk), str) and rec[uk]:
                                        rec[uk] = _strip_url_secrets(rec[uk])
                            src_url = str(rec.get("source_url") or "").strip()
                            rec["book_url"] = src_url
                            src_type = str(rec.get("source_type") or "").strip().lower()
                            provider_id = str(rec.get("provider_id") or "").strip()
                            if src_type != "local":
                                rec["source_id"] = provider_id
                        elif table == "reading_progress":
                            try:
                                sr = float(rec.get("scroll_ratio") or 0.0)
                            except (TypeError, ValueError):
                                sr = 0.0
                            try:
                                pct = float(rec.get("progress_pct") or 0.0)
                            except (TypeError, ValueError):
                                pct = 0.0
                            if math.isfinite(sr) and math.isfinite(pct) and sr <= 0.0 < pct:
                                rec["scroll_ratio"] = round(min(1.0, pct / 100.0), 4)
                        items.append(rec)
                    tables_data[table] = items

                reader_prefs = _export_sanitized_kv_prefs(
                    conn, "reader_prefs", root=root, include_sensitive=include_sensitive
                )
        except sqlite3.Error:
            pass

    custom_sources: list[dict[str, Any]] = []
    raw_custom = _read_json(root / _CUSTOM_EBOOK_SOURCES_FILENAME)
    raw_list: list[Any] = []
    if isinstance(raw_custom, list):
        raw_list = raw_custom
    elif isinstance(raw_custom, dict):
        if isinstance(raw_custom.get("sources"), list):
            raw_list = raw_custom["sources"]
        elif raw_custom:
            raw_list = [raw_custom]
    for entry in raw_list:
        if not isinstance(entry, dict):
            continue
        cleaned_src = (
            copy.deepcopy(entry) if include_sensitive else _sanitize_custom_ebook_source(entry, root=root)
        )
        if cleaned_src:
            custom_sources.append(cleaned_src)

    source_enabled: dict[str, bool] = {}
    raw_state = _read_json(root / _EBOOK_SOURCE_STATE_FILENAME)
    if isinstance(raw_state, dict) and isinstance(raw_state.get("enabled"), dict):
        for sk, sv in raw_state["enabled"].items():
            ks = str(sk or "").strip()
            if ks and not _is_sensitive_key_name(ks) and isinstance(sv, bool):
                source_enabled[ks] = sv

    has_any = (
        any(tables_data.values())
        or bool(reader_prefs)
        or bool(custom_sources)
        or bool(source_enabled)
    )
    if not has_any:
        return None
    return {
        "schema": 1,
        **tables_data,
        "reader_prefs": reader_prefs,
        "custom_sources": custom_sources,
        "source_enabled": source_enabled,
    }


def _count_ebook_library_state_items(data: dict) -> int:
    books_n = sum(1 for r in (data.get("books") or ()) if isinstance(r, dict) and str(r.get("book_id") or "").strip()) if isinstance(data.get("books"), list) else 0
    prog_n = sum(1 for r in (data.get("reading_progress") or ()) if isinstance(r, dict) and str(r.get("book_id") or "").strip()) if isinstance(data.get("reading_progress"), list) else 0
    bm_n = sum(1 for r in (data.get("bookmarks") or ()) if isinstance(r, dict) and str(r.get("bookmark_id") or "").strip() and str(r.get("book_id") or "").strip()) if isinstance(data.get("bookmarks"), list) else 0
    ann_n = sum(1 for r in (data.get("annotations") or ()) if isinstance(r, dict) and str(r.get("annotation_id") or "").strip() and str(r.get("book_id") or "").strip()) if isinstance(data.get("annotations"), list) else 0
    col_n = sum(1 for r in (data.get("collections") or ()) if isinstance(r, dict) and str(r.get("collection_id") or "").strip() and str(r.get("name") or "").strip()) if isinstance(data.get("collections"), list) else 0
    src_n = sum(1 for r in (data.get("custom_sources") or ()) if isinstance(r, dict) and _sanitize_custom_ebook_source(r) is not None) if isinstance(data.get("custom_sources"), list) else 0
    primary = books_n + prog_n + bm_n + ann_n + col_n + src_n
    if primary > 0:
        return primary
    prefs = data.get("reader_prefs")
    enabled = data.get("source_enabled")
    return (len(prefs) if isinstance(prefs, dict) else 0) + (len(enabled) if isinstance(enabled, dict) else 0)


def _stage_ebook_library_state(
    root: Path,
    stage_dir: Path,
    data: dict,
) -> tuple[int, list[_StagedTarget]]:
    if not isinstance(data, dict):
        return 0, []
    from .ebook_store import EbookStore

    _reject_reparse_path(root, context="电子书配置目录")
    target_db = _reject_reparse_path(root / EBOOK_LIBRARY_DB_FILENAME, context="电子书状态数据库")
    db_stage_dir = stage_dir / "ebook"
    db_stage_dir.mkdir(parents=True, exist_ok=True)
    staged_db = db_stage_dir / EBOOK_LIBRARY_DB_FILENAME

    has_db_content = any(
        isinstance(data.get(tbl), list) and bool(data.get(tbl)) for tbl in _EBOOK_TABLES
    ) or (isinstance(data.get("reader_prefs"), dict) and bool(data.get("reader_prefs")))

    staged_items: list[_StagedTarget] = []
    now = time.time()

    db_counts = 0
    prefs_count = 0
    if has_db_content:
        _seed_staged_db_from_existing(target_db, staged_db)
        store = EbookStore(base_dir=db_stage_dir)
        try:

            def _op(conn: sqlite3.Connection) -> tuple[int, int]:
                op_primary = 0
                op_prefs = 0
                col_id_remap: dict[str, str] = {}

                def _ensure_book_exists(book_id: str) -> None:
                    row = conn.execute("SELECT 1 FROM books WHERE book_id = ?", (book_id,)).fetchone()
                    if row is None:
                        conn.execute(
                            "INSERT OR IGNORE INTO books (book_id, title, added_at) VALUES (?, ?, ?)",
                            (book_id, book_id, now),
                        )

                with conn:
                    # 1. books
                    book_rows = data.get("books")
                    if isinstance(book_rows, list):
                        cols = _EBOOK_TABLES["books"]
                        placeholders = ", ".join("?" for _ in cols)
                        sql = f"INSERT OR REPLACE INTO books ({', '.join(cols)}) VALUES ({placeholders})"
                        defaults: dict[str, Any] = {
                            "source_type": "online",
                            "provider_id": "",
                            "source_name": "",
                            "remote_id": "",
                            "title": "未命名书籍",
                            "subtitle": "",
                            "authors_json": "[]",
                            "isbn": "",
                            "language": "",
                            "publisher": "",
                            "pub_year": "",
                            "category": "",
                            "description": "",
                            "format": "",
                            "file_path": "",
                            "file_size": 0,
                            "content_sha256": "",
                            "cover_path": "",
                            "cover_url": "",
                            "source_url": "",
                            "total_chapters": 0,
                            "total_pages": 0,
                            "word_count": 0,
                            "status": "ready",
                            "is_favorite": 0,
                            "tags_json": "[]",
                            "added_at": now,
                            "last_opened_at": 0.0,
                        }
                        for row in book_rows:
                            if not isinstance(row, dict):
                                continue
                            bid = str(row.get("book_id") or "").strip()
                            if not bid:
                                continue
                            supplied: dict[str, Any] = {
                                c: row[c] for c in cols if c != "book_id" and c in row and row[c] is not None
                            }
                            for pk in ("file_path", "cover_path"):
                                if isinstance(supplied.get(pk), str) and supplied[pk]:
                                    supplied[pk] = _strip_user_profile_path(supplied[pk], root=root)
                            if isinstance(supplied.get("cover_url"), str) and supplied["cover_url"]:
                                supplied["cover_url"] = _unwrap_web_proxy_image_url(supplied["cover_url"])
                            if isinstance(supplied.get("source_url"), str) and supplied["source_url"]:
                                supplied["source_url"] = _strip_url_secrets(supplied["source_url"])
                            for ts_k in ("added_at", "last_opened_at"):
                                if ts_k in supplied:
                                    supplied[ts_k] = _normalize_timestamp_sec(
                                        supplied[ts_k],
                                        default=(now if ts_k == "added_at" else 0.0),
                                    )
                            existing = conn.execute(
                                "SELECT * FROM books WHERE book_id = ?", (bid,)
                            ).fetchone()
                            if existing is None:
                                rec = dict(defaults)
                                rec.update(supplied)
                                if not str(rec.get("format") or "").strip() and str(rec.get("source_type") or "").strip().lower() == "local":
                                    rec["format"] = "txt"
                                rec["book_id"] = bid
                                cur = conn.execute(sql, [rec[c] for c in cols])
                            else:
                                # Update in place: INSERT OR REPLACE would delete the row and
                                # cascade away offline chapters, progress, notes and collection
                                # links. Keep this machine's local paths and richer Desktop
                                # metadata over redacted/empty Web capsule defaults.
                                for pk in ("file_path", "cover_path"):
                                    if existing[pk] or not str(supplied.get(pk) or "").strip():
                                        supplied.pop(pk, None)
                                for sk in (
                                    "description",
                                    "category",
                                    "subtitle",
                                    "isbn",
                                    "language",
                                    "publisher",
                                    "pub_year",
                                    "provider_id",
                                    "source_name",
                                    "remote_id",
                                    "cover_url",
                                    "source_url",
                                    "content_sha256",
                                ):
                                    if sk in supplied and not str(supplied[sk] or "").strip() and str(existing[sk] or "").strip():
                                        supplied.pop(sk, None)
                                if "title" in supplied:
                                    inc_title = str(supplied["title"] or "").strip()
                                    ex_title = str(existing["title"] or "").strip()
                                    if not inc_title or (inc_title == bid and ex_title not in ("", bid)):
                                        supplied.pop("title", None)
                                for jk in ("authors_json", "tags_json"):
                                    if (
                                        jk in supplied
                                        and str(supplied[jk] or "").strip() in ("", "[]")
                                        and str(existing[jk] or "").strip() not in ("", "[]")
                                    ):
                                        supplied.pop(jk, None)
                                for nk in ("word_count", "total_chapters", "total_pages", "file_size"):
                                    if nk in supplied:
                                        inc_n = _safe_nonneg_int(supplied[nk], 0)
                                        ex_n = _safe_nonneg_int(existing[nk], 0)
                                        if inc_n <= ex_n:
                                            supplied.pop(nk, None)
                                        else:
                                            supplied[nk] = inc_n
                                if "format" in supplied:
                                    inc_fmt = str(supplied["format"] or "").strip().lower().lstrip(".")
                                    ex_fmt = str(existing["format"] or "").strip().lower().lstrip(".")
                                    if not inc_fmt or (inc_fmt == "stream" and ex_fmt):
                                        supplied.pop("format", None)
                                    else:
                                        supplied["format"] = inc_fmt
                                if "source_type" in supplied:
                                    inc_st = str(supplied["source_type"] or "").strip().lower()
                                    ex_st = str(existing["source_type"] or "").strip().lower()
                                    if (ex_st in ("local", "offline") or str(existing["file_path"] or "").strip()) and inc_st in ("", "online"):
                                        supplied.pop("source_type", None)
                                if "status" in supplied:
                                    inc_stat = str(supplied["status"] or "").strip().lower()
                                    ex_stat = str(existing["status"] or "").strip().lower()
                                    if ex_stat in ("local", "offline") and inc_stat in ("", "ready"):
                                        supplied.pop("status", None)
                                if "added_at" in supplied:
                                    inc_add = float(supplied["added_at"] or 0.0)
                                    ex_add = float(existing["added_at"] or 0.0)
                                    if ex_add > 0.0 and (inc_add <= 0.0 or inc_add > ex_add):
                                        supplied.pop("added_at", None)
                                if "last_opened_at" in supplied:
                                    inc_open = float(supplied["last_opened_at"] or 0.0)
                                    ex_open = float(existing["last_opened_at"] or 0.0)
                                    if inc_open <= ex_open:
                                        supplied.pop("last_opened_at", None)
                                if not supplied:
                                    op_primary += 1
                                    continue
                                assignments = ", ".join(f"{c} = ?" for c in supplied)
                                cur = conn.execute(
                                    f"UPDATE books SET {assignments} WHERE book_id = ?",
                                    [*supplied.values(), bid],
                                )
                            cur.close()
                            op_primary += 1

                    # 2. reading_progress
                    prog_rows = data.get("reading_progress")
                    if isinstance(prog_rows, list):
                        cols = _EBOOK_TABLES["reading_progress"]
                        placeholders = ", ".join("?" for _ in cols)
                        sql = f"INSERT OR REPLACE INTO reading_progress ({', '.join(cols)}) VALUES ({placeholders})"
                        p_defaults: dict[str, Any] = {
                            "chapter_index": 0,
                            "page_index": 0,
                            "total_pages": 0,
                            "char_offset": 0,
                            "scroll_ratio": 0.0,
                            "progress_pct": 0.0,
                            "layout_mode": "dual",
                            "zoom_factor": 1.0,
                            "reading_seconds": 0,
                            "updated_at": now,
                        }
                        for row in prog_rows:
                            if not isinstance(row, dict):
                                continue
                            bid = str(row.get("book_id") or "").strip()
                            if not bid:
                                continue
                            _ensure_book_exists(bid)
                            rec = dict(p_defaults)
                            for c in cols:
                                if c in row and row[c] is not None:
                                    rec[c] = row[c]
                            raw_upd = row.get("updated_at") if row.get("updated_at") is not None else row.get("updatedAt")
                            inc_ts = _normalize_timestamp_sec(raw_upd, default=0.0) if raw_upd is not None else now
                            inc_sec = _safe_nonneg_int(rec.get("reading_seconds"), 0)
                            ex_rp = conn.execute(
                                "SELECT reading_seconds, updated_at FROM reading_progress WHERE book_id = ?",
                                (bid,),
                            ).fetchone()
                            if ex_rp is not None:
                                ex_ts = float(ex_rp["updated_at"] or 0.0)
                                ex_sec = _safe_nonneg_int(ex_rp["reading_seconds"], 0)
                                if inc_ts < ex_ts:
                                    if inc_sec > ex_sec:
                                        cur_sec = conn.execute(
                                            "UPDATE reading_progress SET reading_seconds = ? WHERE book_id = ?",
                                            (inc_sec, bid),
                                        )
                                        cur_sec.close()
                                    op_primary += 1
                                    continue
                                rec["reading_seconds"] = max(ex_sec, inc_sec)
                            else:
                                rec["reading_seconds"] = inc_sec
                            rec["updated_at"] = inc_ts if inc_ts > 0.0 else now
                            rec["book_id"] = bid
                            cur = conn.execute(sql, [rec[c] for c in cols])
                            cur.close()
                            op_primary += 1

                    # 3. bookmarks
                    bm_rows = data.get("bookmarks")
                    if isinstance(bm_rows, list):
                        cols = _EBOOK_TABLES["bookmarks"]
                        placeholders = ", ".join("?" for _ in cols)
                        sql = f"INSERT OR REPLACE INTO bookmarks ({', '.join(cols)}) VALUES ({placeholders})"
                        bm_defaults: dict[str, Any] = {
                            "chapter_index": 0,
                            "page_index": 0,
                            "char_offset": 0,
                            "title": "",
                            "excerpt": "",
                            "created_at": now,
                        }
                        for row in bm_rows:
                            if not isinstance(row, dict):
                                continue
                            bmid = str(row.get("bookmark_id") or "").strip()
                            bid = str(row.get("book_id") or "").strip()
                            if not bmid or not bid:
                                continue
                            _ensure_book_exists(bid)
                            rec = dict(bm_defaults)
                            for c in cols:
                                if c in row and row[c] is not None:
                                    rec[c] = row[c]
                            rec["created_at"] = _normalize_timestamp_sec(rec.get("created_at"), default=now)
                            rec["bookmark_id"] = bmid
                            rec["book_id"] = bid
                            cur = conn.execute(sql, [rec[c] for c in cols])
                            cur.close()
                            op_primary += 1

                    # 4. annotations
                    ann_rows = data.get("annotations")
                    if isinstance(ann_rows, list):
                        cols = _EBOOK_TABLES["annotations"]
                        placeholders = ", ".join("?" for _ in cols)
                        sql = f"INSERT OR REPLACE INTO annotations ({', '.join(cols)}) VALUES ({placeholders})"
                        ann_defaults: dict[str, Any] = {
                            "chapter_index": 0,
                            "chapter_title": "",
                            "page_index": 0,
                            "start_offset": 0,
                            "end_offset": 0,
                            "quote_text": "",
                            "note_text": "",
                            "color_key": "sand",
                            "created_at": now,
                            "updated_at": now,
                        }
                        for row in ann_rows:
                            if not isinstance(row, dict):
                                continue
                            aid = str(row.get("annotation_id") or "").strip()
                            bid = str(row.get("book_id") or "").strip()
                            if not aid or not bid:
                                continue
                            _ensure_book_exists(bid)
                            rec = dict(ann_defaults)
                            for c in cols:
                                if c in row and row[c] is not None:
                                    rec[c] = row[c]
                            rec["color_key"] = _normalize_ebook_color_key(rec.get("color_key"))
                            raw_created = (
                                row.get("created_at") if row.get("created_at") is not None else row.get("createdAt")
                            )
                            raw_upd = (
                                row.get("updated_at") if row.get("updated_at") is not None else row.get("updatedAt")
                            )
                            has_explicit_ts = raw_upd is not None or raw_created is not None
                            inc_created = (
                                _normalize_timestamp_sec(raw_created, default=0.0)
                                if raw_created is not None
                                else now
                            )
                            inc_ts = (
                                _normalize_timestamp_sec(raw_upd, default=0.0)
                                if raw_upd is not None
                                else inc_created
                            )
                            ex_ann = conn.execute(
                                "SELECT created_at, updated_at FROM annotations WHERE annotation_id = ?",
                                (aid,),
                            ).fetchone()
                            if ex_ann is not None:
                                ex_ts = float(ex_ann["updated_at"] or ex_ann["created_at"] or 0.0)
                                cmp_ts = inc_ts if has_explicit_ts else now
                                if cmp_ts < ex_ts:
                                    op_primary += 1
                                    continue
                                ex_created = float(ex_ann["created_at"] or 0.0)
                                if ex_created > 0.0 and (inc_created <= 0.0 or ex_created < inc_created):
                                    inc_created = ex_created
                            rec["created_at"] = inc_created if inc_created > 0.0 else now
                            rec["updated_at"] = inc_ts if inc_ts > 0.0 else rec["created_at"]
                            rec["annotation_id"] = aid
                            rec["book_id"] = bid
                            cur = conn.execute(sql, [rec[c] for c in cols])
                            cur.close()
                            op_primary += 1

                    # 5. collections (respecting UNIQUE(name))
                    col_rows = data.get("collections")
                    if isinstance(col_rows, list):
                        for row in col_rows:
                            if not isinstance(row, dict):
                                continue
                            cid = str(row.get("collection_id") or "").strip()
                            cname = str(row.get("name") or "").strip()
                            if not cid or not cname:
                                continue
                            existing_by_name = conn.execute(
                                "SELECT collection_id FROM collections WHERE name = ?", (cname,)
                            ).fetchone()
                            if existing_by_name is not None and str(existing_by_name["collection_id"]) != cid:
                                col_id_remap[cid] = str(existing_by_name["collection_id"])
                            else:
                                # Upsert (not REPLACE) so existing book links are not cascaded away.
                                cur = conn.execute(
                                    "INSERT INTO collections (collection_id, name, icon, sort_order, created_at) "
                                    "VALUES (?, ?, ?, ?, ?) ON CONFLICT(collection_id) DO UPDATE SET "
                                    "name = excluded.name, icon = excluded.icon, sort_order = excluded.sort_order",
                                    (
                                        cid,
                                        cname,
                                        str(row.get("icon") or "folder"),
                                        int(row.get("sort_order") or 0),
                                        _normalize_timestamp_sec(row.get("created_at"), default=now),
                                    ),
                                )
                                cur.close()
                            op_primary += 1

                    # 6. book_collection_map
                    map_rows = data.get("book_collection_map")
                    if isinstance(map_rows, list):
                        for row in map_rows:
                            if not isinstance(row, dict):
                                continue
                            raw_cid = str(row.get("collection_id") or "").strip()
                            cid = col_id_remap.get(raw_cid, raw_cid)
                            bid = str(row.get("book_id") or "").strip()
                            if not cid or not bid:
                                continue
                            has_c = conn.execute("SELECT 1 FROM collections WHERE collection_id = ?", (cid,)).fetchone()
                            has_b = conn.execute("SELECT 1 FROM books WHERE book_id = ?", (bid,)).fetchone()
                            if has_c is not None and has_b is not None:
                                cur = conn.execute(
                                    "INSERT OR REPLACE INTO book_collection_map (collection_id, book_id, added_at) "
                                    "VALUES (?, ?, ?)",
                                    (cid, bid, _normalize_timestamp_sec(row.get("added_at"), default=now)),
                                )
                                cur.close()

                    # 7. reader_prefs
                    prefs_map = data.get("reader_prefs")
                    if isinstance(prefs_map, dict):
                        for pk, pv in prefs_map.items():
                            ks = str(pk or "").strip()
                            if not ks or _is_sensitive_key_name(ks):
                                continue
                            cur = conn.execute(
                                "INSERT OR REPLACE INTO reader_prefs (key, value) VALUES (?, ?)",
                                (ks, str(pv)),
                            )
                            cur.close()
                            op_prefs += 1

                return op_primary, op_prefs

            run_locked = getattr(store, "_run_locked", None)
            if callable(run_locked):
                db_counts, prefs_count = run_locked(_op)
            else:
                db_counts, prefs_count = _op(store._connect())
        finally:
            store.close()

        _finalize_staged_sqlite_db(staged_db)
        staged_items.append(
            _StagedTarget(kind="db", dst=target_db, stage_path=staged_db, section=_EBOOK_LIBRARY_STATE_VIRTUAL)
        )

    # Restore custom ebook sources to custom_ebook_sources.json
    src_count = 0
    raw_custom = data.get("custom_sources")
    if isinstance(raw_custom, list) and raw_custom:
        cleaned_sources: list[dict[str, Any]] = []
        for entry in raw_custom:
            if not isinstance(entry, dict):
                continue
            cs = _sanitize_custom_ebook_source(entry, root=root)
            if cs is not None:
                cleaned_sources.append(cs)
        if cleaned_sources:
            custom_dst = _reject_reparse_path(root / _CUSTOM_EBOOK_SOURCES_FILENAME, context="自定义电子书源")
            custom_stage = stage_dir / "custom_ebook_sources.staged.json"
            _stage_json_payload(custom_stage, cleaned_sources)
            staged_items.append(
                _StagedTarget(kind="json", dst=custom_dst, stage_path=custom_stage, section=_EBOOK_LIBRARY_STATE_VIRTUAL)
            )
            src_count = len(cleaned_sources)

    # Restore source enabled overrides to ebook_source_state.json
    enabled_count = 0
    raw_enabled = data.get("source_enabled")
    if isinstance(raw_enabled, dict) and raw_enabled:
        clean_en = {
            str(k).strip(): bool(v)
            for k, v in raw_enabled.items()
            if str(k or "").strip() and not _is_sensitive_key_name(str(k))
        }
        if clean_en:
            state_dst = _reject_reparse_path(root / _EBOOK_SOURCE_STATE_FILENAME, context="电子书源状态文件")
            existing_state = _read_json(state_dst)
            merged_state: dict[str, Any] = (
                copy.deepcopy(existing_state) if isinstance(existing_state, dict) else {"schema": "cozone.ebook-source-state.v1"}
            )
            merged_state.setdefault("schema", "cozone.ebook-source-state.v1")
            cur_en = merged_state.get("enabled") if isinstance(merged_state.get("enabled"), dict) else {}
            cur_en.update(clean_en)
            merged_state["enabled"] = cur_en
            merged_state.setdefault("health", {})
            state_stage = stage_dir / "ebook_source_state.staged.json"
            _stage_json_payload(state_stage, merged_state)
            staged_items.append(
                _StagedTarget(kind="json", dst=state_dst, stage_path=state_stage, section=_EBOOK_LIBRARY_STATE_VIRTUAL)
            )
            enabled_count = len(clean_en)

    primary_total = db_counts + src_count
    total = primary_total if primary_total > 0 else (prefs_count + enabled_count)
    return total, staged_items


def _import_ebook_library_state(root: Path, data: dict) -> int:
    if not isinstance(data, dict):
        return 0
    return _run_staged_import(
        root,
        "电子书配置目录",
        lambda stage_dir: _stage_ebook_library_state(root, stage_dir, data),
    )


def _export_comic_state(root: Path, *, include_sensitive: bool = False) -> dict | None:
    """Snapshot comic shelf, reading progress & non-sensitive prefs from comic_state.db (read-only URI)."""
    _reject_reparse_path(root, context="漫画配置目录")
    db_path = root / COMIC_STATE_DB_FILENAME
    if not _is_safe_regular_file(db_path):
        return None
    tables_data: dict[str, list[dict[str, Any]]] = {tbl: [] for tbl in _COMIC_TABLES}
    prefs: dict[str, str] = {}
    try:
        with _readonly_sqlite_snapshot(db_path) as conn:
            for table, cols in _COMIC_TABLES.items():
                ord_sql = " ORDER BY source ASC, id ASC" if ("source" in cols and "id" in cols) else ""
                try:
                    rows = _sql_exec_close(conn, f"SELECT {', '.join(cols)} FROM {table}{ord_sql}")
                except sqlite3.Error:
                    rows = []
                items: list[dict[str, Any]] = []
                for row in rows:
                    rec: dict[str, Any] = {c: row[c] for c in cols}
                    if not include_sensitive:
                        if table == "shelf" and isinstance(rec.get("cover"), str) and rec["cover"]:
                            cov = rec["cover"].strip()
                            if cov.lower().startswith(("http://", "https://", "file://")):
                                rec["cover"] = _strip_url_secrets(cov)
                            elif _USER_PROFILE_PREFIX_RE.match(cov) or _WINDOWS_DRIVE_PREFIX_RE.match(cov):
                                rec["cover"] = _strip_user_profile_path(cov, root=root)
                        elif table == "progress" and isinstance(rec.get("chapter"), str) and "://" in rec["chapter"]:
                            rec["chapter"] = _strip_url_secrets(rec["chapter"])
                    items.append(rec)
                tables_data[table] = items

            prefs = _export_sanitized_kv_prefs(conn, "prefs", root=root, include_sensitive=include_sensitive)
    except sqlite3.Error:
        return None
    if not any(tables_data.values()) and not prefs:
        return None
    return {
        "schema": 1,
        **tables_data,
        "prefs": prefs,
    }


def _count_comic_state_items(data: dict) -> int:
    shelf_n = sum(
        1
        for r in (data.get("shelf") or ())
        if isinstance(r, dict) and str(r.get("source") or "").strip() and str(r.get("id") or "").strip()
    ) if isinstance(data.get("shelf"), list) else 0
    prog_n = sum(
        1
        for r in (data.get("progress") or ())
        if isinstance(r, dict) and str(r.get("source") or "").strip() and str(r.get("id") or "").strip()
    ) if isinstance(data.get("progress"), list) else 0
    if shelf_n + prog_n > 0:
        return shelf_n + prog_n
    prefs = data.get("prefs")
    return len(prefs) if isinstance(prefs, dict) else 0


def _stage_comic_state(root: Path, stage_dir: Path, data: dict) -> tuple[int, _StagedTarget | None]:
    if not isinstance(data, dict):
        return 0, None
    from .comic_store import ComicStore

    _reject_reparse_path(root, context="漫画配置目录")
    target_db = _reject_reparse_path(root / COMIC_STATE_DB_FILENAME, context="漫画状态数据库")
    db_stage_dir = stage_dir / "comic"
    db_stage_dir.mkdir(parents=True, exist_ok=True)
    staged_db = db_stage_dir / COMIC_STATE_DB_FILENAME
    _seed_staged_db_from_existing(target_db, staged_db)

    store = ComicStore(base=db_stage_dir)
    if store.problem:
        raise ValueError(f"初始化临时漫画数据库失败: {store.problem}")

    now = time.time()
    shelf_n = 0
    prog_n = 0
    prefs_n = 0
    with store._db() as conn:
        shelf_rows = data.get("shelf")
        if isinstance(shelf_rows, list):
            for row in shelf_rows:
                if not isinstance(row, dict):
                    continue
                src_k = str(row.get("source") or "").strip()
                cid = str(row.get("id") or "").strip()
                if not src_k or not cid:
                    continue
                cover = str(row.get("cover") or "")
                if cover.strip().lower().startswith(("http://", "https://")):
                    cover = _strip_url_secrets(cover)
                conn.execute(
                    "INSERT OR REPLACE INTO shelf(source, id, title, cover, subtitle, added) VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        src_k,
                        cid,
                        str(row.get("title") or ""),
                        cover,
                        str(row.get("subtitle") or ""),
                        _normalize_timestamp_sec(row.get("added"), default=now),
                    ),
                )
                shelf_n += 1

        prog_rows = data.get("progress")
        if isinstance(prog_rows, list):
            for row in prog_rows:
                if not isinstance(row, dict):
                    continue
                src_k = str(row.get("source") or "").strip()
                cid = str(row.get("id") or "").strip()
                if not src_k or not cid:
                    continue
                chap = str(row.get("chapter") or "")
                if "://" in chap:
                    chap = _strip_url_secrets(chap)
                raw_at = row.get("at") if row.get("at") is not None else row.get("updated_at")
                inc_at = _normalize_timestamp_sec(raw_at, default=0.0) if raw_at is not None else now
                ex_prog = conn.execute(
                    "SELECT at FROM progress WHERE source = ? AND id = ?",
                    (src_k, cid),
                ).fetchone()
                if ex_prog is not None:
                    ex_at = float(ex_prog[0] or 0.0)
                    if inc_at < ex_at:
                        prog_n += 1
                        continue
                conn.execute(
                    "INSERT OR REPLACE INTO progress(source, id, chapter, chapter_title, page, pages, mode, rtl, at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        src_k,
                        cid,
                        chap,
                        str(row.get("chapter_title") or ""),
                        _safe_nonneg_int(row.get("page"), 0),
                        _safe_nonneg_int(row.get("pages"), 0),
                        str(row.get("mode") or "vertical"),
                        int(bool(row.get("rtl", False))),
                        inc_at if inc_at > 0.0 else now,
                    ),
                )
                prog_n += 1

        prefs_map = data.get("prefs")
        if isinstance(prefs_map, dict):
            for pk, pv in prefs_map.items():
                ks = str(pk or "").strip()
                if not ks or _is_sensitive_key_name(ks):
                    continue
                conn.execute("INSERT OR REPLACE INTO prefs(key, value) VALUES (?, ?)", (ks, str(pv)))
                prefs_n += 1

    _finalize_staged_sqlite_db(staged_db)
    total = shelf_n + prog_n
    return (total if total > 0 else prefs_n), _StagedTarget(
        kind="db", dst=target_db, stage_path=staged_db, section=_COMIC_STATE_VIRTUAL
    )


def _import_comic_state(root: Path, data: dict) -> int:
    if not isinstance(data, dict):
        return 0

    def _stage(stage_dir: Path) -> tuple[int, list[_StagedTarget]]:
        cnt, st = _stage_comic_state(root, stage_dir, data)
        return cnt, ([st] if st is not None else [])

    return _run_staged_import(root, "漫画配置目录", _stage)


def _task_record_id(rec: dict) -> str:
    spec = rec.get("spec")
    if isinstance(spec, dict):
        tid = str(spec.get("id") or "").strip()
        if tid:
            return tid
    return str(rec.get("id") or "").strip()


def _task_active_key(rec: dict) -> tuple[str, str, str] | None:
    spec = rec.get("spec")
    if not isinstance(spec, dict):
        return None
    raw_url = str(spec.get("url") or "").strip()
    if not raw_url:
        return None
    clean_url = _strip_url_secrets(raw_url) or raw_url
    return (
        str(spec.get("platform") or "").strip().lower(),
        str(spec.get("kind") or "").strip().lower(),
        clean_url.rstrip("/").lower(),
    )


def _is_untouched_queued_task(rec: dict) -> bool:
    if str(rec.get("status") or "").strip().lower() != "queued":
        return False
    try:
        return not int(rec.get("ok") or 0) and not int(rec.get("fail") or 0) and not int(rec.get("skip") or 0)
    except (TypeError, ValueError):
        return False


def _dedupe_task_records(records: list[dict]) -> list[dict]:
    out: list[dict] = []
    idx_by_id: dict[str, int] = {}
    for rec in records:
        if not isinstance(rec, dict):
            continue
        tid = _task_record_id(rec)
        if tid:
            if tid in idx_by_id:
                out[idx_by_id[tid]] = rec
                continue
            idx_by_id[tid] = len(out)
        out.append(rec)
    return out


def _merge_tasks_base_and_delta(base_records: list[dict], delta_records: list[dict]) -> tuple[list[dict], int]:
    """Merge base tasks.json with tasks_readonly_delta.json without dropping any distinct queued tasks."""
    base = _dedupe_task_records(base_records)
    delta = _dedupe_task_records(delta_records)
    if not delta:
        return base, 0

    merged = list(base)
    idx_by_id: dict[str, int] = {}
    active_keys: set[tuple[str, str, str]] = set()
    for idx, rec in enumerate(merged):
        tid = _task_record_id(rec)
        if tid:
            idx_by_id[tid] = idx
        if str(rec.get("status") or "").strip().lower() in _TASK_UNFINISHED_STATUSES:
            akey = _task_active_key(rec)
            if akey is not None:
                active_keys.add(akey)

    merged_delta_count = 0
    for rec in delta:
        tid = _task_record_id(rec)
        if tid and tid in idx_by_id:
            merged[idx_by_id[tid]] = rec
            merged_delta_count += 1
            continue
        akey = _task_active_key(rec)
        if _is_untouched_queued_task(rec) and akey is not None and akey in active_keys:
            continue
        if tid:
            idx_by_id[tid] = len(merged)
        if str(rec.get("status") or "").strip().lower() in _TASK_UNFINISHED_STATUSES and akey is not None:
            active_keys.add(akey)
        merged.append(rec)
        merged_delta_count += 1

    return merged, merged_delta_count


def _redact_task_record(rec: dict, *, root: Path | None = None, include_sensitive: bool = False) -> dict:
    cleaned = copy.deepcopy(rec)
    if include_sensitive:
        return cleaned
    for k in list(cleaned.keys()):
        if _is_sensitive_key_name(str(k)):
            cleaned.pop(k, None)
    if isinstance(cleaned.get("folder"), str) and cleaned["folder"]:
        cleaned["folder"] = _strip_user_profile_path(cleaned["folder"], root=root)
    spec = cleaned.get("spec")
    if isinstance(spec, dict):
        for sk in list(spec.keys()):
            if _is_sensitive_key_name(str(sk)):
                spec.pop(sk, None)
        if isinstance(spec.get("url"), str) and spec["url"]:
            spec["url"] = _strip_url_secrets(spec["url"])
        if isinstance(spec.get("out_dir"), str) and spec["out_dir"]:
            spec["out_dir"] = ""
        opts = spec.get("options")
        if isinstance(opts, dict):
            for ok in list(opts.keys()):
                if _is_sensitive_key_name(str(ok)):
                    opts.pop(ok, None)
    return cleaned


def _read_task_list_readonly(path: Path) -> tuple[list[dict], bool]:
    existed = os.path.lexists(path) and not _is_reparse_or_link(path) and not _has_reparse_ancestor(path)
    data = _read_json(path)
    if isinstance(data, list):
        return [d for d in data if isinstance(d, dict)], existed
    bak_p = _durable.bak_path(path)
    bak_data = _read_json(bak_p)
    if isinstance(bak_data, list):
        return [d for d in bak_data if isinstance(d, dict)], (existed or bak_p.is_file())
    return [], existed


def _export_tasks_snapshot(root: Path, *, include_sensitive: bool = False) -> tuple[list[dict] | None, dict[str, Any]]:
    base_records, _base_existed = _read_task_list_readonly(root / TASKS_SNAPSHOT_FILENAME)
    delta_records, delta_present = _read_task_list_readonly(root / TASKS_READONLY_DELTA_FILENAME)

    merged_raw, merged_added = _merge_tasks_base_and_delta(base_records, delta_records)
    merged_clean = [
        _redact_task_record(rec, root=root, include_sensitive=include_sensitive)
        for rec in merged_raw
    ]
    notices: list[str] = []
    if delta_present:
        notices.append(
            f"检测到 {TASKS_READONLY_DELTA_FILENAME}（{len(delta_records)} 条只读增量任务），"
            f"已安全合并入任务快照（共 {len(merged_clean)} 条）"
        )
    summary: dict[str, Any] = {
        "tasks_readonly_delta_present": bool(delta_present),
        "tasks_readonly_delta_file": TASKS_READONLY_DELTA_FILENAME if delta_present else "",
        "tasks_readonly_delta_count": len(delta_records),
        "tasks_base_count": len(base_records),
        "tasks_merged_count": merged_added,
        "tasks_snapshot_count": len(merged_clean),
        "notices": notices,
    }
    if not merged_clean:
        return None, summary
    return merged_clean, summary


def _count_section_items(fname: str, data: Any) -> int:
    if fname in ("settings.json", MUSIC_DOWNLOADER_PREFS_FILENAME) and isinstance(data, dict):
        return len(data)
    if fname == _CINEMA_STATE_VIRTUAL and isinstance(data, dict):
        total = 0
        for table in _CINEMA_TABLES:
            rows = data.get(table)
            if isinstance(rows, list):
                total += sum(1 for r in rows if isinstance(r, dict) and r.get("item_key"))
        return total
    if fname == _MUSIC_LIBRARY_STATE_VIRTUAL and isinstance(data, dict):
        fav_n = sum(
            1
            for r in (data.get("favorites") or ())
            if isinstance(r, dict)
            and str(
                r.get("track_id")
                or (r.get("payload") or {}).get("track_id")
                or (r.get("payload") or {}).get("id")
                or r.get("id")
                or ""
            ).strip()
        ) if isinstance(data.get("favorites"), list) else 0
        pl_n = sum(1 for r in (data.get("playlists") or ()) if isinstance(r, dict)) if isinstance(data.get("playlists"), list) else 0
        if fav_n + pl_n > 0:
            return fav_n + pl_n
        prefs = data.get("prefs")
        return len(prefs) if isinstance(prefs, dict) else 0
    if fname == _MUSIC_TASTE_SUMMARY_VIRTUAL and isinstance(data, dict):
        return _count_music_taste_summary_items(data)
    if fname == _HIFI_AUDIO_PREFS_VIRTUAL and isinstance(data, dict):
        return len(data)
    if fname == _EBOOK_LIBRARY_STATE_VIRTUAL and isinstance(data, dict):
        return _count_ebook_library_state_items(data)
    if fname == _COMIC_STATE_VIRTUAL and isinstance(data, dict):
        return _count_comic_state_items(data)
    if fname == TASKS_SNAPSHOT_FILENAME and isinstance(data, list):
        return sum(1 for r in data if isinstance(r, dict))
    if fname == "vhub_sources.json" and isinstance(data, dict):
        cs = data.get("custom_sources")
        tg = data.get("toggles")
        n = (len(cs) if isinstance(cs, list) else 0) + (len(tg) if isinstance(tg, dict) else 0)
        return n
    if fname == "vhub_modules.json" and isinstance(data, dict):
        return len(data)
    if fname == "keyword_watches.json":
        if isinstance(data, dict) and isinstance(data.get("watches"), list):
            return len(data["watches"])
        if isinstance(data, list):
            return len(data)
        return len(data) if isinstance(data, dict) else 0
    if fname == "music_last_session.json" and isinstance(data, dict):
        for key in ("queue", "tracks", "items"):
            if isinstance(data.get(key), list):
                return len(data[key])
        return len(data)
    if fname in ("live-prefs.json", "live_prefs.json", "live-custom-sources.json", "live_custom_sources.json"):
        if isinstance(data, dict) and isinstance(data.get("sources"), list):
            return len(data["sources"])
        if isinstance(data, (dict, list)):
            return len(data)
        return 0
    if isinstance(data, dict):
        if isinstance(data.get("sources"), list):
            return len(data["sources"])
        if isinstance(data.get("favorites"), list):
            return len(data["favorites"])
        if isinstance(data.get("subscriptions"), list):
            return len(data["subscriptions"])
        if isinstance(data.get("watches"), list):
            return len(data["watches"])
        if isinstance(data.get("rules"), list):
            return len(data["rules"])
        if isinstance(data.get("items"), (dict, list)):
            return len(data["items"])
        return 1 if not data else len(data)
    if isinstance(data, list):
        return len(data)
    return 0


def _validate_dict_table_section(
    fname: str,
    data: Any,
    *,
    list_tables: Iterable[str] = (),
    dict_keys: Iterable[str] = (),
) -> None:
    if not isinstance(data, dict):
        raise ValueError(f"{fname} 格式无效：必须是 JSON 对象")
    for tbl in list_tables:
        if tbl in data and data[tbl] is not None and not isinstance(data[tbl], list):
            raise ValueError(f"{fname} 表 {tbl} 必须是数组")
        if isinstance(data.get(tbl), list) and any(not isinstance(r, dict) for r in data[tbl]):
            raise ValueError(f"{fname} 表 {tbl} 行必须是对象")
    for map_k in dict_keys:
        if map_k in data and data[map_k] is not None and not isinstance(data[map_k], dict):
            raise ValueError(f"{fname} {map_k} 必须是对象")


def _sanitize_snapshot_string(text: str, *, key_hint: str = "") -> str:
    trimmed = _CTRL_WS_EDGE_RE.sub("", str(text or "").strip())
    if not trimmed:
        return ""
    compact_head = _CTRL_WS_ALL_RE.sub("", trimmed).lower()
    if any(compact_head.startswith(f"{bad}:") for bad in _FORBIDDEN_URL_SCHEMES):
        return ""
    try:
        sp = urlsplit(trimmed)
    except ValueError:
        sp = None
    if sp is not None and sp.path.lower().rstrip("/") == "/api/proxy/image" and sp.query:
        return _unwrap_web_proxy_image_url(trimmed)
    kh = key_hint.strip().lower()
    looks_url = (
        any(hint in kh for hint in _SNAPSHOT_URL_KEY_HINTS)
        or "://" in trimmed
        or trimmed.startswith(("/", "//", "./", "../", "?"))
        or bool(_RELATIVE_QUERY_URL_RE.match(trimmed))
    )
    if looks_url:
        return _strip_url_secrets(trimmed)
    return trimmed


def _sanitize_snapshot_value(val: Any, *, key_hint: str = "", depth: int = 0) -> Any:
    if depth > 16:
        return None
    if isinstance(val, str):
        return _sanitize_snapshot_string(val, key_hint=key_hint)
    if isinstance(val, dict):
        if _is_welfare_or_private_web_record(val):
            return None
        return _sanitize_snapshot_dict(val, depth=depth + 1)
    if isinstance(val, list):
        out_list: list[Any] = []
        for item in val:
            if isinstance(item, str):
                cleaned_s = _sanitize_snapshot_string(item, key_hint=key_hint)
                if cleaned_s or not item.strip():
                    out_list.append(cleaned_s)
            elif isinstance(item, dict):
                if _is_welfare_or_private_web_record(item):
                    continue
                out_list.append(_sanitize_snapshot_dict(item, depth=depth + 1))
            elif isinstance(item, list):
                out_list.append(_sanitize_snapshot_value(item, key_hint=key_hint, depth=depth + 1))
            else:
                out_list.append(copy.deepcopy(item))
        return out_list
    return copy.deepcopy(val)


def _sanitize_snapshot_dict(raw: dict, *, depth: int = 0) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    for k, v in raw.items():
        ks = str(k or "").strip()
        kl = ks.lower()
        if (
            not ks
            or kl in _FORBIDDEN_PROTO_KEYS
            or _is_sensitive_key_name(kl)
            or _is_welfare_or_vhub_key(ks)
        ):
            continue
        if v is None and kl in _NULLABLE_LIST_FIELD_KEYS:
            cleaned[ks] = []
            continue
        if kl in ("ts", "updated_at", "updatedat", "added_at", "created_at") and v is not None:
            cleaned[ks] = _normalize_timestamp_sec(v, default=0.0)
            continue
        if isinstance(v, dict) and _is_welfare_or_private_web_record(v):
            continue
        cleaned[ks] = _sanitize_snapshot_value(v, key_hint=kl, depth=depth + 1)
    return cleaned


def _sanitize_live_snapshots(raw_snaps: Any) -> dict[str, Any] | list[dict[str, Any]]:
    if isinstance(raw_snaps, dict):
        snaps: dict[str, Any] = {}
        for sk, sv in raw_snaps.items():
            sks = str(sk or "").strip()
            if (
                not sks
                or sks in _FORBIDDEN_PROTO_KEYS
                or _is_sensitive_key_name(sks)
                or _is_welfare_or_vhub_key(sks)
                or not isinstance(sv, dict)
                or _is_welfare_or_private_web_record(sv)
            ):
                continue
            snaps[sks] = _sanitize_snapshot_dict(sv)
        return snaps
    if isinstance(raw_snaps, list):
        out_list: list[dict[str, Any]] = []
        for sv in raw_snaps:
            if not isinstance(sv, dict) or _is_welfare_or_private_web_record(sv):
                continue
            out_list.append(_sanitize_snapshot_dict(sv))
        return out_list
    return {}


def _normalize_live_recent_channel(raw: dict) -> dict[str, Any] | None:
    if not isinstance(raw, dict) or _is_welfare_or_private_web_record(raw):
        return None
    key = str(raw.get("key") or raw.get("channel_key") or raw.get("channel_id") or raw.get("id") or "").strip()
    if (
        not key
        or len(key) > 256
        or "://" in key
        or _is_welfare_or_vhub_key(key)
    ):
        return None
    name = " ".join(str(raw.get("name") or raw.get("title") or key).split())[:160] or key
    out: dict[str, Any] = {}
    for k, v in raw.items():
        ks = str(k or "").strip()
        kl = ks.lower()
        if not ks or _is_sensitive_key_name(kl) or kl in _FORBIDDEN_PROTO_KEYS:
            continue
        if kl in ("stream_url", "logo_url", "icon") and isinstance(v, str):
            continue
        out[ks] = copy.deepcopy(v)
    out["key"] = key
    out["name"] = name
    if "region" in raw and isinstance(raw.get("region"), str):
        out["region"] = raw["region"].strip().lower()[:32]
    grp = str(raw.get("group") or raw.get("category") or "").strip()[:120]
    if grp:
        out["group"] = grp
        out.setdefault("category", grp)
    elif "category" in raw and isinstance(raw.get("category"), str) and raw["category"].strip():
        out["category"] = raw["category"].strip()[:80]
    logo_raw = raw.get("logo") or raw.get("logo_url") or raw.get("icon") or ""
    logo = _unwrap_web_proxy_image_url(logo_raw)
    if logo:
        out["logo"] = logo
    elif "logo" in out:
        out["logo"] = ""
    raw_url = raw.get("url") or raw.get("stream_url") or ""
    if isinstance(raw_url, str) and raw_url.strip():
        safe_u = _sanitize_http_url(raw_url)
        if safe_u:
            out["url"] = safe_u
        else:
            out.pop("url", None)
    if "backup_urls" in out:
        if out["backup_urls"] is None:
            out["backup_urls"] = []
        elif isinstance(out["backup_urls"], list):
            out["backup_urls"] = [
                su for bu in out["backup_urls"] if isinstance(bu, str) and (su := _strip_url_secrets(bu))
            ]
    st = str(raw.get("source_type") or "").strip().lower()
    out["source_type"] = st if st in ("hls", "stream", "youtube_live") else "hls"
    if raw.get("ts") is not None or raw.get("updated_at") is not None:
        out["ts"] = _normalize_timestamp_sec(
            raw.get("ts") if raw.get("ts") is not None else raw.get("updated_at"),
            default=0.0,
        )
    return out


def _normalize_live_prefs_section(
    raw: dict,
    *,
    extra_recent: Any = None,
    extra_last_key: Any = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in raw.items():
        ks = str(k or "").strip()
        kl = ks.lower()
        if not ks or _is_sensitive_key_name(kl) or kl in _FORBIDDEN_PROTO_KEYS:
            continue
        if kl in ("favorites", "recent_channels", "last_channel_key"):
            continue
        if kl in ("favorite_snapshots", "recent_snapshots"):
            snaps = _sanitize_live_snapshots(v)
            if snaps:
                out[kl] = snaps
            continue
        if kl == "recent_channel_ids" and v is None:
            out[ks] = []
            continue
        out[ks] = copy.deepcopy(v)

    if isinstance(raw.get("favorites"), list):
        favs = _dedupe_live_favorites(raw["favorites"])
        if favs or "favorites" in raw:
            out["favorites"] = favs
    elif "favorites" in raw and raw["favorites"] is None:
        out["favorites"] = []

    raw_recent = raw.get("recent_channels") if isinstance(raw.get("recent_channels"), list) else extra_recent
    if isinstance(raw_recent, list):
        norm_recent: list[dict[str, Any]] = []
        seen_rk: set[str] = set()
        for item in raw_recent:
            clean_ch = _normalize_live_recent_channel(item) if isinstance(item, dict) else None
            if clean_ch is None or clean_ch["key"] in seen_rk:
                continue
            seen_rk.add(clean_ch["key"])
            norm_recent.append(clean_ch)
        if norm_recent or "recent_channels" in raw:
            out["recent_channels"] = norm_recent
            if norm_recent and "recent_channel_ids" not in out:
                out["recent_channel_ids"] = [ch["key"] for ch in norm_recent]
    elif "recent_channels" in raw and raw["recent_channels"] is None:
        out["recent_channels"] = []

    raw_last = raw.get("last_channel_key") if raw.get("last_channel_key") is not None else extra_last_key
    if isinstance(raw_last, str):
        clean_last = raw_last.strip()
        if (
            clean_last
            and len(clean_last) <= 256
            and "://" not in clean_last
            and not _is_welfare_or_vhub_key(clean_last)
        ):
            out["last_channel_key"] = clean_last
        elif not clean_last and "last_channel_key" in raw:
            out["last_channel_key"] = ""

    return out


def _normalize_live_custom_channel(raw: dict) -> dict[str, Any] | None:
    if not isinstance(raw, dict) or _is_welfare_or_private_web_record(raw):
        return None
    url = _sanitize_http_url(str(raw.get("url") or raw.get("stream_url") or ""))
    if not url:
        return None
    name = " ".join(str(raw.get("name") or raw.get("title") or "未命名频道").split())[:160] or "未命名频道"
    key = str(raw.get("key") or raw.get("id") or f"{name}:{url}").strip()[:256]
    backups: list[str] = []
    seen_b: set[str] = {url}
    if isinstance(raw.get("backup_urls"), list):
        for bu in raw["backup_urls"]:
            if not isinstance(bu, str):
                continue
            clean_bu = _sanitize_http_url(bu)
            if clean_bu and clean_bu not in seen_b:
                seen_b.add(clean_bu)
                backups.append(clean_bu)
                if len(backups) >= 16:
                    break
    logo = _unwrap_web_proxy_image_url(raw.get("logo") or raw.get("logo_url") or "")
    return {
        "key": key,
        "name": name,
        "category": str(raw.get("category") or raw.get("group") or "自定义").strip()[:80] or "自定义",
        "region": str(raw.get("region") or "custom").strip()[:32] or "custom",
        "url": url,
        "logo": logo,
        "backup_urls": backups,
    }


def _normalize_live_custom_source_entry(raw: dict, *, strip_secrets: bool = True) -> dict[str, Any] | None:
    if not isinstance(raw, dict) or _is_welfare_or_private_web_record(raw):
        return None
    out: dict[str, Any] = {}
    for k, v in raw.items():
        ks = str(k or "").strip()
        kl = ks.lower()
        if not ks or _is_sensitive_key_name(kl) or kl in _FORBIDDEN_PROTO_KEYS:
            continue
        if kl in ("url", "channels", "added_at", "updated_at"):
            continue
        out[ks] = copy.deepcopy(v)

    raw_url = raw.get("url")
    clean_url = ""
    if isinstance(raw_url, str) and raw_url.strip():
        clean_url = _strip_url_secrets(raw_url) if strip_secrets else raw_url.strip()
        if clean_url:
            out["url"] = clean_url

    channels: list[dict[str, Any]] = []
    has_channels_key = isinstance(raw.get("channels"), list)
    if has_channels_key:
        for ch in raw["channels"]:
            clean_ch = _normalize_live_custom_channel(ch) if isinstance(ch, dict) else None
            if clean_ch is not None:
                channels.append(clean_ch)
        if channels or not clean_url:
            out["channels"] = channels
    elif "channels" in raw and raw["channels"] is None:
        out["channels"] = []

    if not clean_url and not channels:
        return None

    name = " ".join(str(raw.get("name") or "自定义直播源").split())[:120] or "自定义直播源"
    out["name"] = name
    src_id = str(raw.get("key") or raw.get("id") or "").strip()
    if src_id:
        out.setdefault("key", src_id)
        if "id" in raw:
            out["id"] = str(raw["id"]).strip() or src_id
    elif clean_url:
        out["key"] = "custom-" + hashlib.sha256(clean_url.encode("utf-8")).hexdigest()[:12]
    else:
        out["key"] = "custom-" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:12]

    if raw.get("updated_at") is not None:
        upd = _normalize_timestamp_sec(raw.get("updated_at"), default=0.0)
        out["updated_at"] = upd
        if raw.get("added_at") is None:
            out["added_at"] = upd
    if raw.get("added_at") is not None:
        out["added_at"] = _normalize_timestamp_sec(raw.get("added_at"), default=0.0)

    return out


def _normalize_live_custom_sources_section(
    raw: dict | list,
    *,
    strip_secrets: bool = True,
) -> dict[str, Any] | list[dict[str, Any]]:
    if isinstance(raw, list):
        sources: list[dict[str, Any]] = []
        for entry in raw:
            clean = _normalize_live_custom_source_entry(entry, strip_secrets=strip_secrets) if isinstance(entry, dict) else None
            if clean is not None:
                sources.append(clean)
        return {"version": 1, "sources": sources}

    out = copy.deepcopy(raw)
    if "sources" in out and (out["sources"] is None or isinstance(out["sources"], list)):
        cleaned_sources: list[dict[str, Any]] = []
        for entry in out["sources"] or ():
            clean = _normalize_live_custom_source_entry(entry, strip_secrets=strip_secrets) if isinstance(entry, dict) else None
            if clean is not None:
                cleaned_sources.append(clean)
        out["sources"] = cleaned_sources
    out.setdefault("version", 1)
    return out


def _convert_web_music_last_queue(raw_queue: Any, *, now_ts: float | None = None) -> dict[str, Any] | None:
    if not isinstance(raw_queue, dict):
        return None
    raw_tracks = raw_queue.get("tracks")
    if not isinstance(raw_tracks, list):
        raw_tracks = raw_queue.get("queue") if isinstance(raw_queue.get("queue"), list) else raw_queue.get("items")
    if not isinstance(raw_tracks, list):
        return None

    tracks: list[dict[str, Any]] = []
    for item in raw_tracks:
        if not isinstance(item, dict) or _is_welfare_or_private_web_record(item):
            continue
        clean_t = _normalize_music_track_entry(item)
        if clean_t.get("track_id") or clean_t.get("title"):
            tracks.append(clean_t)
    if not tracks:
        return None

    raw_idx = raw_queue.get(
        "currentIndex",
        raw_queue.get("current_index", raw_queue.get("active_index", raw_queue.get("index", 0))),
    )
    try:
        idx_val = int(raw_idx) if not isinstance(raw_idx, bool) and raw_idx is not None else 0
    except (TypeError, ValueError):
        idx_val = 0
    active_index = max(0, min(idx_val, len(tracks) - 1))

    raw_mode = str(raw_queue.get("mode") or raw_queue.get("play_mode") or "loop").strip().lower()
    play_mode = raw_mode if raw_mode in ("loop", "one", "shuffle") else "loop"
    raw_quality = str(raw_queue.get("quality") or "").strip().lower()
    quality = raw_quality if raw_quality in ("standard", "exhigh", "lossless", "hires") else ""

    if raw_queue.get("positionSec") is not None:
        pos_s = _safe_nonneg_float(raw_queue.get("positionSec"), 0.0)
    elif raw_queue.get("position_sec") is not None:
        pos_s = _safe_nonneg_float(raw_queue.get("position_sec"), 0.0)
    elif raw_queue.get("position_s") is not None:
        pos_s = _safe_nonneg_float(raw_queue.get("position_s"), 0.0)
    elif raw_queue.get("currentTime") is not None:
        pos_s = _safe_nonneg_float(raw_queue.get("currentTime"), 0.0)
    elif raw_queue.get("position_ms") is not None:
        pos_s = _safe_nonneg_float(raw_queue.get("position_ms"), 0.0) / 1000.0
    else:
        pos_s = 0.0

    active_tr = tracks[active_index]
    cur_id = _normalize_music_track_id(
        raw_queue.get("currentId") or raw_queue.get("current_id") or active_tr.get("track_id") or "",
        source=str(active_tr.get("source") or ""),
        rid=str(active_tr.get("rid") or ""),
    )
    cur_rid = str(raw_queue.get("currentRid") or raw_queue.get("current_rid") or active_tr.get("rid") or "").strip()
    now = time.time() if now_ts is None else float(now_ts)
    upd = _normalize_timestamp_sec(
        raw_queue.get("updated_at") if raw_queue.get("updated_at") is not None else raw_queue.get("updatedAt"),
        default=now,
    )
    out: dict[str, Any] = {
        "schema": 1,
        "active_index": active_index,
        "queue": tracks,
        "play_mode": play_mode,
        "position_s": round(pos_s, 3),
        "position_sec": round(pos_s, 3),
        "current_id": cur_id,
        "current_rid": cur_rid,
        "updated_at": upd if upd > 0.0 else now,
    }
    if quality:
        out["quality"] = quality
    return out


def _normalize_music_library_section(
    data: dict,
    *,
    extra_playlists: Any = None,
    now_ts: float | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    now = time.time() if now_ts is None else float(now_ts)
    prefs: dict[str, str] = {}
    if isinstance(data.get("prefs"), dict):
        for pk, pv in data["prefs"].items():
            ks = str(pk or "").strip()
            if ks and not _is_sensitive_key_name(ks):
                prefs[ks] = str(pv)

    favorites: list[dict[str, Any]] = []
    seen_fav_ids: set[str] = set()
    raw_favs = data.get("favorites")
    if isinstance(raw_favs, list):
        for idx, entry in enumerate(raw_favs):
            if not isinstance(entry, dict) or _is_welfare_or_private_web_record(entry):
                continue
            raw_payload = entry.get("payload") if isinstance(entry.get("payload"), dict) else entry
            clean_payload = _normalize_music_track_entry(raw_payload)
            tid = _normalize_music_track_id(
                entry.get("track_id")
                or clean_payload.get("track_id")
                or clean_payload.get("id")
                or entry.get("id")
                or "",
                source=str(clean_payload.get("source") or entry.get("source") or ""),
                rid=str(clean_payload.get("rid") or entry.get("rid") or ""),
            )
            if not tid:
                seed = f"{clean_payload.get('title') or ''}|{clean_payload.get('artist') or ''}"
                if seed.strip("|"):
                    tid = "tr_" + hashlib.sha1(seed.encode("utf-8", errors="ignore")).hexdigest()[:16]
            if not tid or tid in seen_fav_ids:
                continue
            seen_fav_ids.add(tid)
            clean_payload["track_id"] = tid
            raw_ts = (
                entry.get("favorited_at")
                if entry.get("favorited_at") is not None
                else (
                    entry.get("added_at")
                    if entry.get("added_at") is not None
                    else raw_payload.get("added_at")
                )
            )
            fav_ts = _normalize_timestamp_sec(raw_ts, default=now - idx * 0.001)
            if fav_ts <= 0.0:
                fav_ts = now - idx * 0.001
            favorites.append(
                {
                    "track_id": tid,
                    "favorited_at": fav_ts,
                    "payload": clean_payload,
                }
            )

    playlists: list[dict[str, Any]] = []
    seen_pl_keys: set[str] = set()
    combined_pl: list[Any] = []
    if isinstance(data.get("playlists"), list):
        combined_pl.extend(data["playlists"])
    if isinstance(extra_playlists, list):
        combined_pl.extend(extra_playlists)
    for raw_pl in combined_pl:
        if not isinstance(raw_pl, dict) or _is_welfare_or_private_web_record(raw_pl):
            continue
        sp = _sanitize_playlist_dict(raw_pl)
        if sp is None:
            continue
        pkey = (
            f"{sp.get('source', '')}:{sp.get('kind', '')}:{sp.get('playlist_id', '')}"
            if sp.get("playlist_id")
            else str(sp.get("id") or sp.get("name") or sp.get("title") or "")
        ).strip()
        if pkey and pkey in seen_pl_keys:
            continue
        if pkey:
            seen_pl_keys.add(pkey)
        playlists.append(sp)

    last_session = _convert_web_music_last_queue(data.get("last_queue"), now_ts=now)
    music_state = {
        "schema": 1,
        "prefs": prefs,
        "favorites": favorites,
        "playlists": playlists,
    }
    return music_state, last_session


def _convert_web_ebook_sections(
    bookshelf: Any,
    progress: Any,
    bookmarks: Any,
    prefs: Any,
    *,
    notes: Any = None,
    quotes: Any = None,
    now_ts: float | None = None,
) -> dict[str, Any] | None:
    now = time.time() if now_ts is None else float(now_ts)
    reader_prefs: dict[str, str] = {}
    default_layout = "dual"

    if isinstance(prefs, dict):
        raw_theme = prefs.get("paperTheme") if prefs.get("paperTheme") is not None else prefs.get("paper_theme")
        if isinstance(raw_theme, str) and raw_theme.strip():
            reader_prefs["paper_theme"] = raw_theme.strip().lower()[:32]

        raw_size = prefs.get("fontSize") if prefs.get("fontSize") is not None else prefs.get("font_size")
        if raw_size is not None and not isinstance(raw_size, bool):
            try:
                sz = max(12, min(36, int(round(float(raw_size)))))
                reader_prefs["font_size"] = str(sz)
                reader_prefs["reader_font_px"] = str(sz)
            except (TypeError, ValueError):
                pass

        raw_lh = prefs.get("lineHeight") if prefs.get("lineHeight") is not None else prefs.get("line_height")
        if raw_lh is not None and not isinstance(raw_lh, bool):
            try:
                lh = round(max(1.2, min(2.8, float(raw_lh))), 2)
                reader_prefs["line_height"] = str(lh)
            except (TypeError, ValueError):
                pass

        raw_mw = prefs.get("maxWidth") if prefs.get("maxWidth") is not None else prefs.get("max_width")
        if raw_mw is not None and not isinstance(raw_mw, bool):
            try:
                mw = max(480, min(1200, int(round(float(raw_mw)))))
                reader_prefs["max_width"] = str(mw)
            except (TypeError, ValueError):
                pass

        raw_ff = prefs.get("fontFamily") if prefs.get("fontFamily") is not None else prefs.get("font_family")
        if isinstance(raw_ff, str) and raw_ff.strip():
            ff = raw_ff.strip().lower()[:32]
            reader_prefs["font_family"] = ff
            lbl = _WEB_EBOOK_FONT_TO_LABEL.get(ff)
            if lbl:
                reader_prefs["reader_font_label"] = lbl

        raw_mode = prefs.get("readerMode") if prefs.get("readerMode") is not None else prefs.get("reader_mode")
        if isinstance(raw_mode, str) and raw_mode.strip():
            rm = raw_mode.strip().lower()[:32]
            reader_prefs["reader_mode"] = rm
            if rm in ("curl", "slide"):
                reader_prefs["reader_turn_style"] = rm
            elif rm in ("scroll", "none"):
                reader_prefs["reader_turn_style"] = "none"
            elif rm in ("paged", "page"):
                reader_prefs["reader_turn_style"] = "curl"

        raw_spread = prefs.get("pageSpread") if prefs.get("pageSpread") is not None else prefs.get("page_spread")
        if isinstance(raw_spread, str) and raw_spread.strip():
            sp = raw_spread.strip().lower()[:32]
            reader_prefs["page_spread"] = sp
            if sp == "single":
                default_layout = "single"

        handled_pref_keys = {
            "papertheme", "paper_theme", "fontsize", "font_size", "lineheight", "line_height",
            "maxwidth", "max_width", "fontfamily", "font_family", "readermode", "reader_mode",
            "pagespread", "page_spread",
        }
        for pk, pv in prefs.items():
            ks = str(pk or "").strip()
            kl = ks.lower()
            if not ks or kl in handled_pref_keys or _is_sensitive_key_name(kl) or kl in _FORBIDDEN_PROTO_KEYS:
                continue
            if isinstance(pv, (str, int, float, bool)):
                reader_prefs[ks] = str(pv)

    books_by_id: dict[str, dict[str, Any]] = {}
    if isinstance(bookshelf, list):
        for item in bookshelf:
            if not isinstance(item, dict) or _is_welfare_or_private_web_record(item):
                continue
            src_id = str(item.get("provider_id") or item.get("source_id") or item.get("source") or "").strip()
            item_id = str(item.get("remote_id") or item.get("item_id") or item.get("itemId") or "").strip()
            title = str(item.get("title") or item.get("name") or "").strip()
            bid = str(
                item.get("book_id")
                or item.get("bookId")
                or item.get("id")
                or (f"{src_id}:{item_id}" if (src_id and item_id) else (f"book:{title}" if title else ""))
            ).strip()
            if not bid or _is_welfare_or_vhub_key(bid):
                continue
            kind = str(item.get("kind") or "").strip().lower()
            is_local = item.get("is_local") is True or kind == "local"
            src_type = str(item.get("source_type") or ("local" if is_local else "online")).strip() or "online"
            raw_authors = item.get("authors")
            if isinstance(item.get("authors_json"), str) and item["authors_json"].strip():
                authors_json = item["authors_json"]
            elif isinstance(raw_authors, list):
                authors_json = json.dumps(
                    [str(a).strip() for a in raw_authors if a is not None and str(a).strip()],
                    ensure_ascii=False,
                )
            else:
                author_s = str(item.get("author") or "").strip()
                authors_json = json.dumps([author_s] if author_s else [], ensure_ascii=False)
            cover_url = _unwrap_web_proxy_image_url(
                item.get("cover_url") or item.get("cover") or item.get("poster") or ""
            )
            source_url = _strip_url_secrets(
                str(item.get("source_url") or item.get("book_url") or item.get("url") or "")
            )
            added_at = _normalize_timestamp_sec(
                item.get("added_at")
                if item.get("added_at") is not None
                else (item.get("created_at") if item.get("created_at") is not None else item.get("updated_at")),
                default=now,
            )
            last_opened = _normalize_timestamp_sec(
                item.get("last_opened_at") if item.get("last_opened_at") is not None else item.get("updated_at"),
                default=0.0,
            )
            rec: dict[str, Any] = {
                "book_id": bid,
                "source_type": src_type,
                "provider_id": src_id,
                "source_name": str(item.get("source_name") or item.get("sourceName") or "").strip(),
                "remote_id": item_id,
                "title": title or bid,
                "authors_json": authors_json,
                "category": str(item.get("category") or "").strip(),
                "description": str(item.get("description") or item.get("intro") or "").strip(),
                "format": str(item.get("format") or ("" if is_local else "stream")).strip().lower().lstrip("."),
                "cover_url": cover_url,
                "source_url": source_url,
                "total_chapters": _safe_nonneg_int(
                    item.get("total_chapters")
                    if item.get("total_chapters") is not None
                    else item.get("totalChapters"),
                    0,
                ),
                "added_at": added_at if added_at > 0.0 else now,
                "last_opened_at": last_opened,
            }
            if "is_favorite" in item and item["is_favorite"] is not None:
                rec["is_favorite"] = 1 if bool(item["is_favorite"]) else 0
            books_by_id[bid] = rec

    reading_progress: list[dict[str, Any]] = []
    prog_pairs: list[tuple[str, dict[str, Any]]] = []
    if isinstance(progress, dict):
        for pk, pv in progress.items():
            if isinstance(pv, dict) and not _is_welfare_or_private_web_record(pv):
                prog_pairs.append((str(pk or "").strip(), pv))
    elif isinstance(progress, list):
        for pv in progress:
            if isinstance(pv, dict) and not _is_welfare_or_private_web_record(pv):
                prog_pairs.append(("", pv))

    for fallback_bid, pv in prog_pairs:
        bid = str(pv.get("book_id") or pv.get("bookId") or pv.get("id") or fallback_bid).strip()
        if not bid or bid.lower().startswith(("welfare:", "welfare_", "vhub:", "vhub_")):
            continue
        ch_idx = _safe_nonneg_int(
            pv.get("chapter_index") if pv.get("chapter_index") is not None else pv.get("chapterIndex"),
            0,
        )
        tot_ch = _safe_nonneg_int(
            pv.get("total_chapters") if pv.get("total_chapters") is not None else pv.get("totalChapters"),
            0,
        )
        scroll = min(
            1.0,
            _safe_nonneg_float(
                pv.get("scroll_ratio") if pv.get("scroll_ratio") is not None else pv.get("scrollRatio"),
                0.0,
            ),
        )
        explicit_pct: float | None = None
        for pct_k in ("progress_pct", "progressPct", "percent"):
            if pct_k in pv and pv[pct_k] is not None and not isinstance(pv[pct_k], bool):
                try:
                    raw_p = float(pv[pct_k])
                except (TypeError, ValueError):
                    raw_p = -1.0
                if math.isfinite(raw_p) and raw_p >= 0.0:
                    explicit_pct = round(min(100.0, raw_p), 2)
                    break
        eff_tot_ch = tot_ch or int((books_by_id.get(bid) or {}).get("total_chapters") or 0)
        if explicit_pct is not None:
            pct = explicit_pct
        elif eff_tot_ch > 0:
            pct = round(min(100.0, max(0.0, ((ch_idx + scroll) / float(eff_tot_ch)) * 100.0)), 2)
        else:
            pct = round(min(100.0, max(0.0, scroll * 100.0)), 2)
        upd = _normalize_timestamp_sec(
            pv.get("updated_at") if pv.get("updated_at") is not None else pv.get("updatedAt"),
            default=now,
        )
        reading_progress.append(
            {
                "book_id": bid,
                "chapter_index": ch_idx,
                "page_index": _safe_nonneg_int(pv.get("page_index"), 0),
                "total_pages": _safe_nonneg_int(pv.get("total_pages"), 0),
                "char_offset": _safe_nonneg_int(pv.get("char_offset"), 0),
                "scroll_ratio": scroll,
                "progress_pct": pct,
                "layout_mode": str(pv.get("layout_mode") or default_layout).strip() or default_layout,
                "zoom_factor": _safe_nonneg_float(pv.get("zoom_factor"), 1.0) or 1.0,
                "reading_seconds": _safe_nonneg_int(pv.get("reading_seconds"), 0),
                "updated_at": upd if upd > 0.0 else now,
            }
        )
        existing_b = books_by_id.get(bid)
        if existing_b is None:
            p_title = str(pv.get("title") or "").strip()
            p_author = str(pv.get("author") or "").strip()
            p_cover = _unwrap_web_proxy_image_url(pv.get("cover_url") or pv.get("cover") or pv.get("poster") or "")
            p_src = str(pv.get("source_id") or pv.get("source") or "").strip()
            p_url = _strip_url_secrets(str(pv.get("book_url") or pv.get("source_url") or pv.get("url") or ""))
            p_item = str(pv.get("item_id") or pv.get("itemId") or "").strip()
            p_kind = str(pv.get("kind") or "").strip().lower()
            books_by_id[bid] = {
                "book_id": bid,
                "source_type": "local" if p_kind == "local" else "online",
                "provider_id": p_src,
                "remote_id": p_item,
                "title": p_title or bid,
                "authors_json": json.dumps([p_author] if p_author else [], ensure_ascii=False),
                "format": "" if p_kind == "local" else "stream",
                "cover_url": p_cover,
                "source_url": p_url,
                "total_chapters": tot_ch,
                "added_at": upd if upd > 0.0 else now,
                "last_opened_at": upd if upd > 0.0 else now,
            }
        else:
            if tot_ch > 0 and not existing_b.get("total_chapters"):
                existing_b["total_chapters"] = tot_ch
            if upd > float(existing_b.get("last_opened_at") or 0.0):
                existing_b["last_opened_at"] = upd

    bm_rows: list[dict[str, Any]] = []
    ann_rows: list[dict[str, Any]] = []
    seen_bm_ids: set[str] = set()
    seen_ann_ids: set[str] = set()

    def _iter_ebook_entry_groups(container: Any) -> list[tuple[str, list[Any]]]:
        groups: list[tuple[str, list[Any]]] = []
        if isinstance(container, dict):
            for bk, blist in container.items():
                clean_bk = str(bk or "").strip()
                if clean_bk and not _is_welfare_or_vhub_key(clean_bk) and isinstance(blist, list):
                    groups.append((clean_bk, blist))
        elif isinstance(container, list):
            groups.append(("", container))
        return groups

    def _ingest_ebook_entries(container: Any, *, mode: str) -> None:
        for fallback_bid, blist in _iter_ebook_entry_groups(container):
            for idx, bm in enumerate(blist):
                if not isinstance(bm, dict) or _is_welfare_or_private_web_record(bm):
                    continue
                bid = str(bm.get("book_id") or bm.get("bookId") or fallback_bid).strip()
                if not bid or _is_welfare_or_vhub_key(bid):
                    continue
                ch_idx = _safe_nonneg_int(
                    bm.get("chapter_index") if bm.get("chapter_index") is not None else bm.get("chapterIndex"),
                    0,
                )
                ch_title = str(
                    bm.get("chapter_title")
                    if bm.get("chapter_title") is not None
                    else (bm.get("chapterTitle") or "")
                ).strip()
                if mode == "note":
                    quote = str(
                        bm.get("quote")
                        if bm.get("quote") is not None
                        else (
                            bm.get("quote_text")
                            if bm.get("quote_text") is not None
                            else (
                                bm.get("quoteText")
                                if bm.get("quoteText") is not None
                                else (bm.get("excerpt") or bm.get("selected_text") or bm.get("highlight") or "")
                            )
                        )
                    ).strip()
                    note = str(
                        bm.get("note")
                        if bm.get("note") is not None
                        else (
                            bm.get("note_text")
                            if bm.get("note_text") is not None
                            else (
                                bm.get("noteText")
                                if bm.get("noteText") is not None
                                else (bm.get("content") or bm.get("body") or bm.get("text") or "")
                            )
                        )
                    ).strip()
                elif mode == "quote":
                    quote = str(
                        bm.get("quote")
                        if bm.get("quote") is not None
                        else (
                            bm.get("quote_text")
                            if bm.get("quote_text") is not None
                            else (
                                bm.get("quoteText")
                                if bm.get("quoteText") is not None
                                else (bm.get("text") or bm.get("excerpt") or bm.get("content") or bm.get("selected_text") or "")
                            )
                        )
                    ).strip()
                    note = str(
                        bm.get("note")
                        if bm.get("note") is not None
                        else (
                            bm.get("note_text")
                            if bm.get("note_text") is not None
                            else (bm.get("noteText") or bm.get("comment") or "")
                        )
                    ).strip()
                else:
                    quote = str(
                        bm.get("quote")
                        if bm.get("quote") is not None
                        else (
                            bm.get("quote_text")
                            if bm.get("quote_text") is not None
                            else (bm.get("quoteText") or bm.get("excerpt") or bm.get("text") or "")
                        )
                    ).strip()
                    note = str(
                        bm.get("note")
                        if bm.get("note") is not None
                        else (bm.get("note_text") if bm.get("note_text") is not None else (bm.get("noteText") or ""))
                    ).strip()
                if mode in ("note", "quote") and not note and not quote:
                    continue
                created_at = _normalize_timestamp_sec(
                    bm.get("created_at")
                    if bm.get("created_at") is not None
                    else (
                        bm.get("createdAt")
                        if bm.get("createdAt") is not None
                        else (bm.get("updated_at") if bm.get("updated_at") is not None else bm.get("updatedAt"))
                    ),
                    default=now,
                )
                updated_at = _normalize_timestamp_sec(
                    bm.get("updated_at")
                    if bm.get("updated_at") is not None
                    else (
                        bm.get("updatedAt")
                        if bm.get("updatedAt") is not None
                        else (bm.get("created_at") if bm.get("created_at") is not None else bm.get("createdAt"))
                    ),
                    default=created_at if created_at > 0.0 else now,
                )
                entry_id = str(
                    bm.get("id")
                    or bm.get("annotation_id")
                    or bm.get("note_id")
                    or bm.get("quote_id")
                    or bm.get("bookmark_id")
                    or ""
                ).strip()
                as_annotation = mode in ("note", "quote") or bool(note)
                if not entry_id:
                    seed = f"{bid}|{mode}|{ch_idx}|{quote[:64]}|{note[:64]}|{idx}"
                    pref = "ann_" if (mode == "note" or note) else ("qt_" if mode == "quote" else "bm_")
                    entry_id = pref + hashlib.sha1(seed.encode("utf-8", errors="ignore")).hexdigest()[:12]
                if as_annotation:
                    if entry_id in seen_ann_ids:
                        continue
                    seen_ann_ids.add(entry_id)
                    ann_rows.append(
                        {
                            "annotation_id": entry_id,
                            "book_id": bid,
                            "chapter_index": ch_idx,
                            "chapter_title": ch_title,
                            "page_index": _safe_nonneg_int(
                                bm.get("page_index") if bm.get("page_index") is not None else bm.get("pageIndex"),
                                0,
                            ),
                            "start_offset": _safe_nonneg_int(
                                bm.get("start_offset") if bm.get("start_offset") is not None else bm.get("startOffset"),
                                0,
                            ),
                            "end_offset": _safe_nonneg_int(
                                bm.get("end_offset") if bm.get("end_offset") is not None else bm.get("endOffset"),
                                0,
                            ),
                            "quote_text": quote,
                            "note_text": note,
                            "color_key": _normalize_ebook_color_key(
                                bm.get("color_key")
                                if bm.get("color_key") is not None
                                else (bm.get("colorKey") if bm.get("colorKey") is not None else bm.get("color"))
                            ),
                            "created_at": created_at if created_at > 0.0 else now,
                            "updated_at": updated_at if updated_at > 0.0 else (created_at if created_at > 0.0 else now),
                        }
                    )
                else:
                    if entry_id in seen_bm_ids:
                        continue
                    seen_bm_ids.add(entry_id)
                    bm_rows.append(
                        {
                            "bookmark_id": entry_id,
                            "book_id": bid,
                            "chapter_index": ch_idx,
                            "page_index": _safe_nonneg_int(
                                bm.get("page_index") if bm.get("page_index") is not None else bm.get("pageIndex"),
                                0,
                            ),
                            "char_offset": _safe_nonneg_int(
                                bm.get("char_offset") if bm.get("char_offset") is not None else bm.get("charOffset"),
                                0,
                            ),
                            "title": str(bm.get("title") or ch_title or f"第 {ch_idx + 1} 章").strip(),
                            "excerpt": quote,
                            "created_at": created_at if created_at > 0.0 else now,
                        }
                    )

    _ingest_ebook_entries(bookmarks, mode="bookmark")
    _ingest_ebook_entries(notes, mode="note")
    _ingest_ebook_entries(quotes, mode="quote")

    books_list = list(books_by_id.values())
    if not books_list and not reading_progress and not bm_rows and not ann_rows and not reader_prefs:
        return None
    return {
        "schema": 1,
        "books": books_list,
        "reading_progress": reading_progress,
        "bookmarks": bm_rows,
        "annotations": ann_rows,
        "collections": [],
        "book_collection_map": [],
        "reader_prefs": reader_prefs,
        "custom_sources": [],
        "source_enabled": {},
    }


def _canonicalize_bundle_filename(fname: str) -> str:
    if fname == "live_prefs.json":
        return "live-prefs.json"
    if fname == "live_custom_sources.json":
        return "live-custom-sources.json"
    return fname


def _is_effectively_empty_section(canon_name: str, data: Any) -> bool:
    if data is None:
        return True
    if isinstance(data, list):
        return len(data) == 0
    if isinstance(data, dict):
        if not data:
            return True
        if canon_name == _CINEMA_STATE_VIRTUAL:
            return not any(
                isinstance(data.get(tbl), list) and bool(data.get(tbl))
                for tbl in _CINEMA_TABLES
            )
        if canon_name == "live-prefs.json":
            return not any(
                bool(v) if isinstance(v, (list, dict, str)) else v is not None
                for v in data.values()
            )
        if canon_name == "live-custom-sources.json":
            srcs = data.get("sources")
            return (srcs is None or (isinstance(srcs, list) and not srcs)) and all(
                k in ("sources", "version") for k in data
            )
        if canon_name == _MUSIC_LIBRARY_STATE_VIRTUAL:
            return (
                not (isinstance(data.get("favorites"), list) and data["favorites"])
                and not (isinstance(data.get("playlists"), list) and data["playlists"])
                and not (isinstance(data.get("prefs"), dict) and data["prefs"])
                and not isinstance(data.get("last_queue"), dict)
            )
        if canon_name == _EBOOK_LIBRARY_STATE_VIRTUAL:
            return (
                not any(
                    isinstance(data.get(tbl), list) and bool(data.get(tbl))
                    for tbl in (*_EBOOK_TABLES.keys(), "custom_sources", "notes", "quotes")
                )
                and not (isinstance(data.get("reader_prefs"), dict) and bool(data["reader_prefs"]))
                and not (isinstance(data.get("source_enabled"), dict) and bool(data["source_enabled"]))
            )
    return False


def _normalize_ebook_library_state(data: dict) -> dict[str, Any]:
    out = copy.deepcopy(data)
    for tbl in (*_EBOOK_TABLES.keys(), "custom_sources"):
        if tbl in out and out[tbl] is None:
            out[tbl] = []
    for map_k in ("reader_prefs", "source_enabled"):
        if map_k in out and out[map_k] is None:
            out[map_k] = {}

    if isinstance(out.get("books"), list):
        clean_books: list[dict[str, Any]] = []
        for row in out["books"]:
            if not isinstance(row, dict) or _is_welfare_or_private_web_record(row):
                continue
            rec = dict(row)
            bid = str(rec.get("book_id") or "").strip()
            if bid and _is_welfare_or_vhub_key(bid):
                continue
            for ts_k in ("added_at", "last_opened_at"):
                if ts_k in rec and rec[ts_k] is not None:
                    rec[ts_k] = _normalize_timestamp_sec(rec[ts_k], default=0.0)
            if isinstance(rec.get("cover_url"), str) and rec["cover_url"]:
                rec["cover_url"] = _unwrap_web_proxy_image_url(rec["cover_url"])
            if isinstance(rec.get("source_url"), str) and rec["source_url"]:
                rec["source_url"] = _strip_url_secrets(rec["source_url"])
            clean_books.append(rec)
        out["books"] = clean_books

    if isinstance(out.get("reading_progress"), list):
        clean_prog: list[dict[str, Any]] = []
        for row in out["reading_progress"]:
            if not isinstance(row, dict) or _is_welfare_or_private_web_record(row):
                continue
            rec = dict(row)
            bid = str(rec.get("book_id") or "").strip()
            if bid and _is_welfare_or_vhub_key(bid):
                continue
            if "updated_at" in rec and rec["updated_at"] is not None:
                rec["updated_at"] = _normalize_timestamp_sec(rec["updated_at"], default=0.0)
            if "progress_pct" not in rec or rec["progress_pct"] is None:
                for alt_k in ("progressPct", "percent"):
                    if alt_k in rec and rec[alt_k] is not None and not isinstance(rec[alt_k], bool):
                        rec["progress_pct"] = round(min(100.0, _safe_nonneg_float(rec[alt_k], 0.0)), 2)
                        break
            clean_prog.append(rec)
        out["reading_progress"] = clean_prog

    ann_list: list[dict[str, Any]] = []
    seen_ann_ids: set[str] = set()
    if isinstance(out.get("annotations"), list):
        for row in out["annotations"]:
            if not isinstance(row, dict) or _is_welfare_or_private_web_record(row):
                continue
            rec = dict(row)
            aid = str(rec.get("annotation_id") or rec.get("id") or "").strip()
            if aid:
                rec["annotation_id"] = aid
                seen_ann_ids.add(aid)
            if "color_key" in rec:
                rec["color_key"] = _normalize_ebook_color_key(rec["color_key"])
            for ts_k in ("created_at", "updated_at"):
                if ts_k in rec and rec[ts_k] is not None:
                    rec[ts_k] = _normalize_timestamp_sec(rec[ts_k], default=0.0)
            ann_list.append(rec)

    if isinstance(out.get("bookmarks"), list):
        clean_bms: list[dict[str, Any]] = []
        for idx, row in enumerate(out["bookmarks"]):
            if not isinstance(row, dict) or _is_welfare_or_private_web_record(row):
                continue
            rec = dict(row)
            if "created_at" in rec and rec["created_at"] is not None:
                rec["created_at"] = _normalize_timestamp_sec(rec["created_at"], default=0.0)
            if "updated_at" in rec and rec["updated_at"] is not None:
                rec["updated_at"] = _normalize_timestamp_sec(rec["updated_at"], default=0.0)
            raw_note = str(rec.get("note") or rec.get("note_text") or "").strip()
            raw_quote = str(rec.get("quote") or rec.get("quote_text") or rec.get("excerpt") or "").strip()
            if raw_note:
                bid = str(rec.get("book_id") or "").strip()
                aid = str(rec.get("annotation_id") or rec.get("bookmark_id") or rec.get("id") or "").strip()
                if not aid and bid:
                    seed = f"{bid}|{rec.get('chapter_index', 0)}|{raw_quote[:64]}|{raw_note[:64]}|{idx}"
                    aid = "ann_" + hashlib.sha1(seed.encode("utf-8", errors="ignore")).hexdigest()[:12]
                if aid and aid not in seen_ann_ids:
                    seen_ann_ids.add(aid)
                    cts = float(rec.get("created_at") or 0.0)
                    uts = float(rec.get("updated_at") or cts)
                    ann_list.append(
                        {
                            "annotation_id": aid,
                            "book_id": bid,
                            "chapter_index": _safe_nonneg_int(rec.get("chapter_index"), 0),
                            "chapter_title": str(rec.get("chapter_title") or rec.get("title") or "").strip(),
                            "page_index": _safe_nonneg_int(rec.get("page_index"), 0),
                            "start_offset": _safe_nonneg_int(rec.get("start_offset"), 0),
                            "end_offset": _safe_nonneg_int(rec.get("end_offset"), 0),
                            "quote_text": raw_quote,
                            "note_text": raw_note,
                            "color_key": _normalize_ebook_color_key(rec.get("color_key")),
                            "created_at": cts,
                            "updated_at": uts,
                        }
                    )
                continue
            if not rec.get("excerpt") and raw_quote:
                rec["excerpt"] = raw_quote
            if not rec.get("title") and rec.get("chapter_title"):
                rec["title"] = str(rec["chapter_title"]).strip()
            clean_bms.append(rec)
        out["bookmarks"] = clean_bms

    for extra_key in ("notes", "quotes"):
        if extra_key in out:
            if out[extra_key] is None:
                out[extra_key] = []
            elif isinstance(out[extra_key], list):
                for idx, item in enumerate(out[extra_key]):
                    if not isinstance(item, dict) or _is_welfare_or_private_web_record(item):
                        continue
                    bid = str(item.get("book_id") or item.get("bookId") or "").strip()
                    if not bid or _is_welfare_or_vhub_key(bid):
                        continue
                    quote_s = str(
                        item.get("quote")
                        or item.get("quote_text")
                        or item.get("quoteText")
                        or item.get("excerpt")
                        or (item.get("text") if extra_key == "quotes" else "")
                        or ""
                    ).strip()
                    note_s = str(
                        item.get("note")
                        or item.get("note_text")
                        or item.get("noteText")
                        or (item.get("content") or item.get("text") if extra_key == "notes" else "")
                        or ""
                    ).strip()
                    if not quote_s and not note_s:
                        continue
                    aid = str(item.get("annotation_id") or item.get("id") or "").strip()
                    if not aid:
                        seed = f"{bid}|{extra_key}|{quote_s[:64]}|{note_s[:64]}|{idx}"
                        aid = ("ann_" if extra_key == "notes" else "qt_") + hashlib.sha1(seed.encode("utf-8", errors="ignore")).hexdigest()[:12]
                    if aid not in seen_ann_ids:
                        seen_ann_ids.add(aid)
                        cts = _normalize_timestamp_sec(
                            item.get("created_at") if item.get("created_at") is not None else item.get("createdAt"),
                            default=0.0,
                        )
                        uts = _normalize_timestamp_sec(
                            item.get("updated_at") if item.get("updated_at") is not None else item.get("updatedAt"),
                            default=cts,
                        )
                        ann_list.append(
                            {
                                "annotation_id": aid,
                                "book_id": bid,
                                "chapter_index": _safe_nonneg_int(
                                    item.get("chapter_index") if item.get("chapter_index") is not None else item.get("chapterIndex"),
                                    0,
                                ),
                                "chapter_title": str(
                                    item.get("chapter_title") or item.get("chapterTitle") or item.get("title") or ""
                                ).strip(),
                                "page_index": _safe_nonneg_int(
                                    item.get("page_index") if item.get("page_index") is not None else item.get("pageIndex"),
                                    0,
                                ),
                                "start_offset": _safe_nonneg_int(
                                    item.get("start_offset") if item.get("start_offset") is not None else item.get("startOffset"),
                                    0,
                                ),
                                "end_offset": _safe_nonneg_int(
                                    item.get("end_offset") if item.get("end_offset") is not None else item.get("endOffset"),
                                    0,
                                ),
                                "quote_text": quote_s,
                                "note_text": note_s,
                                "color_key": _normalize_ebook_color_key(
                                    item.get("color_key") if item.get("color_key") is not None else item.get("colorKey")
                                ),
                                "created_at": cts,
                                "updated_at": uts,
                            }
                        )
    if ann_list or "annotations" in out:
        out["annotations"] = ann_list

    for tbl in ("collections", "book_collection_map"):
        if isinstance(out.get(tbl), list):
            for row in out[tbl]:
                if isinstance(row, dict):
                    for ts_k in ("created_at", "added_at"):
                        if ts_k in row and row[ts_k] is not None:
                            row[ts_k] = _normalize_timestamp_sec(row[ts_k], default=0.0)

    return out


def _is_web_flat_capsule(bundle: dict) -> bool:
    if not isinstance(bundle, dict):
        return False
    is_web_app = str(bundle.get("app") or "").strip().lower() == _WEB_APP_NAME.lower()
    has_web_keys = bool(_WEB_CAPSULE_KEYS & set(bundle.keys()))
    if is_web_app and has_web_keys:
        return True
    if "files" in bundle and bundle["files"] is not None:
        return False
    if is_web_app:
        return True
    return has_web_keys


def _merge_cinema_web_inputs(
    raw_cinema: dict | None,
    raw_progress: dict | list | None,
    raw_skip: dict | None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    watch_history: list[Any] = []
    watchlist: list[Any] = []
    series_prefs: list[Any] = []
    skip_map: dict[str, Any] = {}

    if isinstance(raw_cinema, dict):
        if isinstance(raw_cinema.get("watch_history"), list):
            watch_history.extend(raw_cinema["watch_history"])
        if isinstance(raw_cinema.get("watchlist"), list):
            watchlist.extend(raw_cinema["watchlist"])
        if isinstance(raw_cinema.get("series_prefs"), list):
            series_prefs.extend(raw_cinema["series_prefs"])
        if isinstance(raw_cinema.get("cinema_skip_markers"), dict):
            skip_map.update(raw_cinema["cinema_skip_markers"])

    if isinstance(raw_progress, list):
        watch_history.extend(raw_progress)
    elif isinstance(raw_progress, dict):
        if any(k in raw_progress for k in ("watch_history", "watchlist", "series_prefs", "cinema_skip_markers")):
            _validate_dict_table_section("cinema_progress", raw_progress, list_tables=_CINEMA_TABLES)
            if isinstance(raw_progress.get("watch_history"), list):
                watch_history.extend(raw_progress["watch_history"])
            if isinstance(raw_progress.get("watchlist"), list):
                watchlist.extend(raw_progress["watchlist"])
            if isinstance(raw_progress.get("series_prefs"), list):
                series_prefs.extend(raw_progress["series_prefs"])
            if isinstance(raw_progress.get("cinema_skip_markers"), dict):
                skip_map.update(raw_progress["cinema_skip_markers"])
        else:
            for ck, cv in raw_progress.items():
                if not isinstance(cv, dict):
                    continue
                entry = copy.deepcopy(cv)
                if not entry.get("item_key") and not entry.get("id"):
                    entry["item_key"] = str(ck or "").strip()
                watch_history.append(entry)

    if isinstance(raw_skip, dict):
        skip_map.update(raw_skip)

    combined: dict[str, Any] = {
        "watch_history": watch_history,
        "watchlist": watchlist,
        "series_prefs": series_prefs,
    }
    return combined, (skip_map if skip_map else None)


def _convert_web_capsule_to_files(bundle: dict) -> dict[str, Any]:
    """Convert a COZONE-Web Schema v1-v3 capsule (flat or dual-envelope) into canonical Desktop ``files`` sections."""
    now = time.time()
    files: dict[str, Any] = {}
    top_level_domains: set[str] = set()

    # 1. Cinema (cinema_state + cinema_progress + cinema_skip_markers)
    raw_cinema = bundle.get("cinema_state")
    raw_cinema_prog = bundle.get("cinema_progress")
    raw_skip = bundle.get("cinema_skip_markers")
    if raw_cinema is not None and not isinstance(raw_cinema, dict):
        raise ValueError("cinema_state 格式无效：必须是 JSON 对象")
    if raw_cinema_prog is not None and not isinstance(raw_cinema_prog, (dict, list)):
        raise ValueError("cinema_progress 格式无效：必须是对象或数组")
    if raw_skip is not None and not isinstance(raw_skip, dict):
        raise ValueError("cinema_skip_markers 格式无效：必须是 JSON 对象")
    if isinstance(raw_cinema, dict):
        _validate_dict_table_section("cinema_state.json", raw_cinema, list_tables=_CINEMA_TABLES)
    if raw_cinema is not None or raw_cinema_prog is not None or raw_skip is not None:
        top_level_domains.add(_CINEMA_STATE_VIRTUAL)
        merged_cinema, merged_skip = _merge_cinema_web_inputs(
            raw_cinema if isinstance(raw_cinema, dict) else None,
            raw_cinema_prog if isinstance(raw_cinema_prog, (dict, list)) else None,
            raw_skip if isinstance(raw_skip, dict) else None,
        )
        norm_cinema = _normalize_cinema_state(
            merged_cinema,
            skip_markers=merged_skip,
            now_ts=now,
        )
        if any(norm_cinema.values()):
            files[_CINEMA_STATE_VIRTUAL] = norm_cinema

    # 2. Live prefs (live_state + live_prefs + live_recent_channels + last_channel_key)
    raw_live_state = bundle.get("live_state")
    raw_live_prefs = bundle.get("live_prefs")
    if raw_live_state is not None and not isinstance(raw_live_state, dict):
        raise ValueError("live_state 格式无效：必须是 JSON 对象")
    if raw_live_prefs is not None and not isinstance(raw_live_prefs, dict):
        raise ValueError("live_prefs 格式无效：必须是 JSON 对象")
    extra_recent = bundle.get("live_recent_channels")
    extra_last_key = bundle.get("last_channel_key")
    live_state_sources: Any = None
    if isinstance(raw_live_state, dict):
        for sk in ("live_custom_sources", "custom_sources"):
            if raw_live_state.get(sk) is not None:
                live_state_sources = raw_live_state[sk]
                break
    if raw_live_state is not None or raw_live_prefs is not None or extra_recent is not None or extra_last_key is not None:
        top_level_domains.add("live-prefs.json")
        combined_live: dict[str, Any] = {}
        if isinstance(raw_live_state, dict):
            for lk, lv in raw_live_state.items():
                if str(lk or "").strip().lower() in ("custom_sources", "live_custom_sources"):
                    continue
                combined_live[lk] = copy.deepcopy(lv)
        if isinstance(raw_live_prefs, dict):
            for lk, lv in raw_live_prefs.items():
                kl = str(lk or "").strip().lower()
                if kl == "favorites" and isinstance(combined_live.get("favorites"), list) and isinstance(lv, list):
                    combined_live["favorites"] = [*combined_live["favorites"], *lv]
                elif kl == "recent_channels" and isinstance(combined_live.get("recent_channels"), list) and isinstance(lv, list):
                    combined_live["recent_channels"] = [*combined_live["recent_channels"], *lv]
                elif kl in ("favorite_snapshots", "recent_snapshots") and isinstance(combined_live.get(kl), dict) and isinstance(lv, dict):
                    merged_snaps = dict(combined_live[kl])
                    merged_snaps.update(lv)
                    combined_live[kl] = merged_snaps
                else:
                    combined_live[lk] = copy.deepcopy(lv)
        norm_lp = _normalize_live_prefs_section(
            combined_live,
            extra_recent=extra_recent,
            extra_last_key=extra_last_key,
        )
        has_lp_data = any(
            bool(v) if isinstance(v, (list, dict, str)) else v is not None
            for v in norm_lp.values()
        )
        if has_lp_data:
            files["live-prefs.json"] = norm_lp

    # 3. Live custom sources (including Web inline channels & live_state.custom_sources)
    raw_live_sources = bundle.get("live_custom_sources")
    if raw_live_sources is not None and not isinstance(raw_live_sources, (list, dict)):
        raise ValueError("live_custom_sources 格式无效：必须是数组或对象")
    if live_state_sources is not None and not isinstance(live_state_sources, (list, dict)):
        raise ValueError("live_state custom_sources 格式无效：必须是数组或对象")
    if raw_live_sources is not None or live_state_sources is not None:
        top_level_domains.add("live-custom-sources.json")
        combined_ls: list[Any] = []
        for src_blk in (live_state_sources, raw_live_sources):
            if isinstance(src_blk, list):
                combined_ls.extend(src_blk)
            elif isinstance(src_blk, dict) and isinstance(src_blk.get("sources"), list):
                combined_ls.extend(src_blk["sources"])
        if combined_ls:
            norm_ls = _normalize_live_custom_sources_section(combined_ls, strip_secrets=True)
            src_list = norm_ls.get("sources") if isinstance(norm_ls, dict) else norm_ls
            if isinstance(src_list, list) and src_list:
                files["live-custom-sources.json"] = norm_ls

    # 4. Music (music_library_state + music_playlists + last_queue -> music_last_session.json)
    raw_music = bundle.get("music_library_state")
    raw_playlists = bundle.get("music_playlists")
    if raw_music is not None and not isinstance(raw_music, dict):
        raise ValueError("music_library_state 格式无效：必须是 JSON 对象")
    if raw_playlists is not None and not isinstance(raw_playlists, list):
        raise ValueError("music_playlists 格式无效：必须是数组")
    if raw_music is not None or raw_playlists is not None:
        top_level_domains.add(_MUSIC_LIBRARY_STATE_VIRTUAL)
        music_in = raw_music if isinstance(raw_music, dict) else {}
        if "favorites" in music_in and music_in["favorites"] is not None and not isinstance(music_in["favorites"], list):
            raise ValueError("music_library_state favorites 必须是数组")
        if "playlists" in music_in and music_in["playlists"] is not None and not isinstance(music_in["playlists"], list):
            raise ValueError("music_library_state playlists 必须是数组")
        if "prefs" in music_in and music_in["prefs"] is not None and not isinstance(music_in["prefs"], dict):
            raise ValueError("music_library_state prefs 必须是对象")
        norm_music, last_session = _normalize_music_library_section(
            music_in,
            extra_playlists=raw_playlists,
            now_ts=now,
        )
        if norm_music["favorites"] or norm_music["playlists"] or norm_music["prefs"]:
            files[_MUSIC_LIBRARY_STATE_VIRTUAL] = norm_music
        if last_session is not None:
            files["music_last_session.json"] = last_session

    # 5. Ebook (ebook_bookshelf + ebook_progress + ebook_bookmarks + ebook_notes + ebook_quotes + ebook_prefs)
    raw_shelf = bundle.get("ebook_bookshelf")
    raw_prog = bundle.get("ebook_progress")
    raw_bms = bundle.get("ebook_bookmarks")
    raw_notes = bundle.get("ebook_notes")
    raw_quotes = bundle.get("ebook_quotes")
    raw_eprefs = bundle.get("ebook_prefs")
    if raw_shelf is not None and not isinstance(raw_shelf, list):
        raise ValueError("ebook_bookshelf 格式无效：必须是数组")
    if raw_prog is not None and not isinstance(raw_prog, (dict, list)):
        raise ValueError("ebook_progress 格式无效：必须是对象或数组")
    if raw_bms is not None and not isinstance(raw_bms, (dict, list)):
        raise ValueError("ebook_bookmarks 格式无效：必须是对象或数组")
    if raw_notes is not None and not isinstance(raw_notes, (dict, list)):
        raise ValueError("ebook_notes 格式无效：必须是对象或数组")
    if raw_quotes is not None and not isinstance(raw_quotes, (dict, list)):
        raise ValueError("ebook_quotes 格式无效：必须是对象或数组")
    if raw_eprefs is not None and not isinstance(raw_eprefs, dict):
        raise ValueError("ebook_prefs 格式无效：必须是 JSON 对象")
    if any(x is not None for x in (raw_shelf, raw_prog, raw_bms, raw_notes, raw_quotes, raw_eprefs)):
        top_level_domains.add(_EBOOK_LIBRARY_STATE_VIRTUAL)
        ebook_state = _convert_web_ebook_sections(
            raw_shelf,
            raw_prog,
            raw_bms,
            raw_eprefs,
            notes=raw_notes,
            quotes=raw_quotes,
            now_ts=now,
        )
        if ebook_state is not None:
            files[_EBOOK_LIBRARY_STATE_VIRTUAL] = ebook_state

    # 6. Top-level settings
    raw_settings = bundle.get("settings")
    if raw_settings is not None:
        if not isinstance(raw_settings, dict):
            raise ValueError("settings 格式无效：必须是 JSON 对象")
        top_level_domains.add("settings.json")
        clean_settings = _redact_settings(raw_settings, strip_machine_paths=False)
        if clean_settings:
            files["settings.json"] = clean_settings

    # 7. Dual-envelope merge: merge ONLY non-None entries from bundle["files"] whose canonical key was NOT
    #    already generated by authoritative top-level conversion (and ignore empty mirrors of handled domains).
    raw_files = bundle.get("files")
    if isinstance(raw_files, dict):
        for raw_fname, raw_val in raw_files.items():
            if raw_val is None:
                continue
            canon_name = _canonicalize_bundle_filename(str(raw_fname))
            if canon_name in files:
                continue
            if canon_name in top_level_domains and _is_effectively_empty_section(canon_name, raw_val):
                continue
            files[canon_name] = copy.deepcopy(raw_val)

    return files


def _validate_and_normalize_bundle(
    bundle: Any,
    *,
    allow_empty: bool = False,
    supported_schemas: frozenset[int] = SUPPORTED_BACKUP_SCHEMAS,
) -> list[tuple[str, Any]]:
    """Validate top-level and per-section JSON schemas BEFORE any file is written on disk."""
    from .legacy_names import LEGACY_APP_NAME

    raw_app = str(bundle.get("app") or "").strip() if isinstance(bundle, dict) else ""
    if not isinstance(bundle, dict) or (
        raw_app not in ("COZONE", _WEB_APP_NAME, LEGACY_APP_NAME)
        and raw_app.lower() != _WEB_APP_NAME.lower()
    ):
        raise ValueError("配置备份文件无效，请选择从设置导出的备份")

    _assert_no_proto_pollution(bundle, context="备份包")

    if "schema" in bundle and bundle["schema"] is not None:
        raw_schema = bundle["schema"]
        if isinstance(raw_schema, bool) or not isinstance(raw_schema, int) or raw_schema not in supported_schemas:
            raise ValueError(f"不支持的备份配置版本: schema={raw_schema!r}")
    if "schema_version" in bundle:
        raw_sv = bundle["schema_version"]
        if isinstance(raw_sv, bool) or not isinstance(raw_sv, int) or raw_sv not in supported_schemas:
            raise ValueError(f"不支持的备份配置版本: schema_version={raw_sv!r}")

    # Bidirectional secret guard: explicitly reject forbidden filenames (incl. browser_bridge.json,
    # db_cache_state.json) and high-entropy bearer/token credentials BEFORE normalizing or writing.
    is_web_flat = _is_web_flat_capsule(bundle)
    if is_web_flat:
        for top_key in bundle:
            ks = str(top_key)
            if _is_forbidden_artifact_name(ks):
                raise ValueError(f"备份包包含受禁止的敏感凭据文件: {ks}")
        raw_files_block = bundle.get("files")
        if raw_files_block is not None:
            if not isinstance(raw_files_block, dict):
                raise ValueError("备份包 files 字段格式无效：必须是 JSON 对象")
            for fname in raw_files_block:
                _check_safe_relative_name(fname, context="配置项")
                if _is_forbidden_artifact_name(fname):
                    raise ValueError(f"备份包包含受禁止的敏感凭据文件: {fname}")
        _assert_no_high_entropy_bearer_tokens(bundle, context="备份包")
        files = _convert_web_capsule_to_files(bundle)
        if not files and not allow_empty:
            raise ValueError("备份文件中不包含任何可恢复的配置项")
    else:
        files = bundle.get("files")
        if not isinstance(files, dict) or (not files and not allow_empty):
            raise ValueError("备份文件中不包含任何可恢复的配置项")
        for fname in files:
            _check_safe_relative_name(fname, context="配置项")
            if _is_forbidden_artifact_name(fname):
                raise ValueError(f"备份包包含受禁止的敏感凭据文件: {fname}")
        _assert_no_high_entropy_bearer_tokens(bundle, context="备份包")

    validated: list[tuple[str, Any]] = []
    synthesized_last_session: dict[str, Any] | None = None
    has_explicit_last_session = isinstance(files.get("music_last_session.json"), dict)

    for fname, data in files.items():
        if fname not in _ALLOWED_BUNDLE_FILES:
            continue
        if data is None:
            continue

        if fname == "settings.json":
            if not isinstance(data, dict):
                raise ValueError("settings.json 格式无效：必须是 JSON 对象")
            validated.append((fname, _redact_settings(data, strip_machine_paths=False)))
        elif fname == _CINEMA_STATE_VIRTUAL:
            _validate_dict_table_section(fname, data, list_tables=_CINEMA_TABLES)
            validated.append((fname, _normalize_cinema_state(data)))
        elif fname == _MUSIC_LIBRARY_STATE_VIRTUAL:
            if not isinstance(data, dict):
                raise ValueError("music_library_state.json 格式无效：必须是 JSON 对象")
            if "favorites" in data and data["favorites"] is not None and not isinstance(data["favorites"], list):
                raise ValueError("music_library_state.json favorites 必须是数组")
            if "playlists" in data and data["playlists"] is not None and not isinstance(data["playlists"], list):
                raise ValueError("music_library_state.json playlists 必须是数组")
            if "prefs" in data and data["prefs"] is not None and not isinstance(data["prefs"], dict):
                raise ValueError("music_library_state.json prefs 必须是对象")
            norm_music, derived_sess = _normalize_music_library_section(data)
            validated.append((fname, norm_music))
            if derived_sess is not None and not has_explicit_last_session:
                synthesized_last_session = derived_sess
        elif fname == _MUSIC_TASTE_SUMMARY_VIRTUAL:
            validated.append((fname, _sanitize_music_taste_summary(data, strict=True)))
        elif fname == _HIFI_AUDIO_PREFS_VIRTUAL:
            validated.append((fname, _sanitize_hifi_audio_prefs_backup(data, strict=True)))
        elif fname == _EBOOK_LIBRARY_STATE_VIRTUAL:
            _validate_dict_table_section(
                fname,
                data,
                list_tables=(*_EBOOK_TABLES.keys(), "custom_sources", "notes", "quotes"),
                dict_keys=("reader_prefs", "source_enabled"),
            )
            validated.append((fname, _normalize_ebook_library_state(data)))
        elif fname == _COMIC_STATE_VIRTUAL:
            _validate_dict_table_section(fname, data, list_tables=_COMIC_TABLES, dict_keys=("prefs",))
            norm_comic = copy.deepcopy(data)
            for tbl in _COMIC_TABLES:
                if tbl in norm_comic and norm_comic[tbl] is None:
                    norm_comic[tbl] = []
            if "prefs" in norm_comic and norm_comic["prefs"] is None:
                norm_comic["prefs"] = {}
            for tbl, ts_k in (("shelf", "added"), ("progress", "at")):
                if isinstance(norm_comic.get(tbl), list):
                    for row in norm_comic[tbl]:
                        if isinstance(row, dict):
                            if row.get(ts_k) is not None:
                                row[ts_k] = _normalize_timestamp_sec(row[ts_k], default=0.0)
                            if tbl == "progress":
                                if "page" in row:
                                    row["page"] = _safe_nonneg_int(row.get("page"), 0)
                                if "pages" in row:
                                    row["pages"] = _safe_nonneg_int(row.get("pages"), 0)
            validated.append((fname, norm_comic))
        elif fname == TASKS_SNAPSHOT_FILENAME:
            if not isinstance(data, list) or any(not isinstance(r, dict) for r in data):
                raise ValueError("tasks.json 格式无效：必须是任务对象数组")
            validated.append((fname, [_redact_task_record(r, include_sensitive=False) for r in data]))
        elif fname == "vhub_modules.json":
            if not isinstance(data, dict):
                raise ValueError("vhub_modules.json 格式无效：必须是 JSON 对象")
            validated.append((fname, _redact_vhub_modules(data, strict=True)))
        elif fname == "vhub_sources.json":
            if not isinstance(data, dict):
                raise ValueError("vhub_sources.json 格式无效：必须是 JSON 对象")
            validated.append((fname, _redact_vhub_sources(data, strict=True)))
        elif fname == "keyword_watches.json":
            if not isinstance(data, (dict, list)):
                raise ValueError("keyword_watches.json 格式无效")
            if isinstance(data, dict) and "watches" in data and data["watches"] is not None and not isinstance(data["watches"], list):
                raise ValueError("keyword_watches.json watches 必须是数组")
            validated.append((fname, _redact_keyword_watches(data)))
        elif fname == MUSIC_DOWNLOADER_PREFS_FILENAME:
            if not isinstance(data, dict):
                raise ValueError("music_downloader_prefs.json 格式无效：必须是 JSON 对象")
            for src_k in ("custom_sources", "custom_music_sources", "music_sources", "sources"):
                if src_k in data and data[src_k] is not None and not isinstance(data[src_k], (list, dict)):
                    raise ValueError(f"music_downloader_prefs.json {src_k} 格式无效")
            validated.append((fname, _redact_music_downloader_prefs(data, strip_machine_paths=False)))
        elif fname == CUSTOM_MUSIC_SOURCES_FILENAME:
            if not isinstance(data, (dict, list)):
                raise ValueError("custom_music_sources.json 格式无效")
            if isinstance(data, dict) and "sources" in data and data["sources"] is not None and not isinstance(data["sources"], list):
                raise ValueError("custom_music_sources.json sources 必须是数组")
            validated.append((fname, _redact_custom_music_sources(data)))
        elif fname == "aggregation_sources.json":
            if not isinstance(data, (dict, list)):
                raise ValueError("aggregation_sources.json 格式无效")
            if isinstance(data, dict) and "sources" in data and data["sources"] is not None and not isinstance(data["sources"], list):
                raise ValueError("aggregation_sources.json sources 必须是数组")
            validated.append((fname, _redact_aggregation_sources(data)))
        elif fname == "music_last_session.json":
            if not isinstance(data, dict):
                raise ValueError("music_last_session.json 格式无效：必须是 JSON 对象")
            validated.append((fname, _redact_music_last_session(data)))
        elif fname == "netdisk_sources.json":
            if not isinstance(data, (dict, list)):
                raise ValueError("netdisk_sources.json 格式无效")
            if isinstance(data, dict) and "sources" in data and data["sources"] is not None and not isinstance(data["sources"], list):
                raise ValueError("netdisk_sources.json sources 必须是数组")
            validated.append((fname, _redact_netdisk_sources(data)))
        elif fname == "automation_rules.json":
            if not isinstance(data, (dict, list)):
                raise ValueError("automation_rules.json 格式无效")
            if isinstance(data, dict) and "rules" in data and data["rules"] is not None and not isinstance(data["rules"], list):
                raise ValueError("automation_rules.json rules 必须是数组")
            validated.append((fname, _redact_automation_rules(data, strip_machine_paths=False)))
        elif fname in ("live-prefs.json", "live_prefs.json"):
            if not isinstance(data, dict):
                raise ValueError("live-prefs.json 格式无效：必须是 JSON 对象")
            validated.append(("live-prefs.json", _normalize_live_prefs_section(data)))
        elif fname in ("live-custom-sources.json", "live_custom_sources.json"):
            if not isinstance(data, (dict, list)):
                raise ValueError("live-custom-sources.json 格式无效")
            validated.append(("live-custom-sources.json", _normalize_live_custom_sources_section(data, strip_secrets=True)))
        elif fname == "library_playback.json":
            if not isinstance(data, dict):
                raise ValueError("library_playback.json 格式无效：必须是 JSON 对象")
            validated.append((fname, copy.deepcopy(data)))
        else:
            if not isinstance(data, (dict, list)):
                raise ValueError(f"{fname} 格式无效：必须是 JSON 对象或数组")
            copied = copy.deepcopy(data)
            if isinstance(copied, dict):
                for lk in list(copied.keys()):
                    if str(lk or "").strip().lower() in _NULLABLE_LIST_FIELD_KEYS and copied[lk] is None:
                        copied[lk] = []
            validated.append((fname, copied))

    if synthesized_last_session is not None:
        validated.append(("music_last_session.json", _redact_music_last_session(synthesized_last_session)))

    if not validated and not allow_empty:
        raise ValueError("备份文件中未识别到有效配置")
    validated.sort(key=lambda pair: (_CANONICAL_SECTION_RANK.get(pair[0], 999), pair[0]))
    return validated


def _read_safe_zip_capsule(src: Path) -> tuple[dict | None, dict]:
    """Safely inspect and parse a .zip capsule rejecting ZipSlip, symlinks, junctions, bombs (>32 MiB), >64 entries & secrets."""
    _reject_reparse_path(src, context="备份压缩包")
    if not src.is_file():
        raise ValueError(f"备份文件不存在或为不安全链接: {src}")
    try:
        disk_size = src.stat().st_size
    except OSError as exc:
        raise ValueError(f"无法读取备份文件: {src}") from exc
    if disk_size > MAX_ZIP_UNCOMPRESSED_BYTES:
        raise ValueError("备份压缩包体积超出 32 MiB 安全上限")

    try:
        with zipfile.ZipFile(src, "r") as zf:
            infos = zf.infolist()
            if not infos:
                raise ValueError("迁移胶囊压缩包为空")
            if len(infos) > MAX_ZIP_ENTRIES:
                raise ValueError(f"迁移胶囊压缩包条目数超出上限 ({len(infos)} > {MAX_ZIP_ENTRIES})")

            declared_total = 0
            seen_names: set[str] = set()
            for info in infos:
                name = _check_safe_relative_name(info.filename, context="压缩包条目")
                # Duplicate entries make the restored data ambiguous (readers disagree on which wins).
                name_key = name.replace("\\", "/").casefold()
                if name_key in seen_names:
                    raise ValueError(f"迁移胶囊压缩包包含重复条目: {name}")
                seen_names.add(name_key)
                unix_mode = (info.external_attr >> 16) & 0xFFFF
                if stat.S_ISLNK(unix_mode):
                    raise ValueError(f"迁移胶囊压缩包包含符号链接条目: {name}")
                if info.create_system == 0 and (info.external_attr & 0x400):
                    raise ValueError(f"迁移胶囊压缩包包含重解析点条目: {name}")
                if _is_forbidden_artifact_name(name):
                    raise ValueError(f"迁移胶囊压缩包包含受禁止的敏感文件: {name}")
                if info.file_size < 0 or info.file_size > MAX_ZIP_UNCOMPRESSED_BYTES:
                    raise ValueError("迁移胶囊压缩包单文件解压体积超出 32 MiB 安全上限")
                declared_total += info.file_size
                if declared_total > MAX_ZIP_UNCOMPRESSED_BYTES:
                    raise ValueError("迁移胶囊压缩包累计解压体积超出 32 MiB 安全上限")

            # Stream-read all entries with strict cumulative byte cap to defeat spoofed-header ZipBombs.
            raw_blobs: dict[str, bytes] = {}
            extra_json_blobs: dict[str, bytes] = {}
            actual_total = 0
            for info in infos:
                if info.is_dir():
                    continue
                chunks: list[bytes] = []
                with zf.open(info, "r") as fp:
                    while True:
                        buf = fp.read(_STREAM_CHUNK_BYTES)
                        if not buf:
                            break
                        actual_total += len(buf)
                        if actual_total > MAX_ZIP_UNCOMPRESSED_BYTES:
                            raise ValueError("迁移胶囊压缩包实际解压数据超出 32 MiB 安全上限")
                        chunks.append(buf)
                blob = b"".join(chunks)
                if info.filename in ("manifest.json", "bundle.json"):
                    raw_blobs[info.filename] = blob
                else:
                    _assert_raw_blob_clean(blob, context=f"压缩包条目 {info.filename}")
                    if info.filename.lower().endswith(".json"):
                        extra_json_blobs[info.filename] = blob
    except zipfile.BadZipFile as exc:
        raise ValueError("迁移胶囊压缩包已损坏或不是有效的 ZIP 文件") from exc

    bundle_blob = raw_blobs.get("bundle.json")
    if bundle_blob is None and len(extra_json_blobs) == 1:
        cand_blob = next(iter(extra_json_blobs.values()))
        try:
            cand_parsed = json.loads(cand_blob.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            cand_parsed = None
        if isinstance(cand_parsed, dict) and _is_web_flat_capsule(cand_parsed):
            bundle_blob = cand_blob
    if bundle_blob is None:
        raise ValueError("迁移胶囊压缩包缺少 bundle.json")
    try:
        bundle = json.loads(bundle_blob.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("迁移胶囊 bundle.json 解析失败") from exc

    manifest: dict | None = None
    if "manifest.json" in raw_blobs:
        try:
            parsed_m = json.loads(raw_blobs["manifest.json"].decode("utf-8-sig"))
            if isinstance(parsed_m, dict):
                manifest = parsed_m
                _assert_no_high_entropy_bearer_tokens(manifest, context="迁移胶囊 manifest.json")
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("迁移胶囊 manifest.json 解析失败") from exc

    return manifest, bundle


def _load_capsule_from_path(src_path: str | Path) -> tuple[dict | None, dict]:
    src = Path(src_path)
    _reject_reparse_path(src, context="备份文件")
    if not src.is_file():
        raise ValueError(f"备份文件不存在: {src}")
    if src.suffix.lower() == ".zip" or zipfile.is_zipfile(src):
        return _read_safe_zip_capsule(src)
    try:
        st = src.stat()
    except OSError as exc:
        raise ValueError(f"无法读取备份文件: {src}") from exc
    if st.st_size > MAX_ZIP_UNCOMPRESSED_BYTES:
        raise ValueError("备份 JSON 文件超出 32 MiB 安全上限")
    try:
        bundle = json.loads(src.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("备份 JSON 文件解析失败") from exc
    return None, bundle


def export_config_bundle(base_dir: Path | None = None, *, include_sensitive: bool = False) -> dict:
    """Export settings, sources, Live TV, Cinema, Ebook, Comic, Vhub, Music, watches & merged task snapshot."""
    root = _reject_reparse_path(Path(base_dir) if base_dir is not None else app_dir(), context="配置目录")
    now_ts = int(time.time())
    bundle: dict = {
        "schema": BACKUP_SCHEMA,
        "app": "COZONE",
        "version": __version__,
        "created_at": now_ts,
        "exported_at": now_ts,
        "redacted": not include_sensitive,
        "files": {},
    }
    for fname in _APP_DIR_JSON_FILES:
        if _is_forbidden_artifact_name(fname):
            continue
        data = _read_json(root / fname)
        if data is None:
            continue
        if fname == "vhub_modules.json":
            if not isinstance(data, dict):
                continue
            data = _redact_vhub_modules(data, strict=False)
        elif fname == "vhub_sources.json":
            if not isinstance(data, dict):
                continue
            data = _redact_vhub_sources(data, strict=False)
        elif fname == "music_last_session.json":
            if not isinstance(data, dict):
                continue
            data = _redact_music_last_session(data)
        elif fname == MUSIC_DOWNLOADER_PREFS_FILENAME:
            if not isinstance(data, dict):
                continue
            if not include_sensitive:
                data = _redact_music_downloader_prefs(data, strip_machine_paths=True, root=root)
        elif fname == CUSTOM_MUSIC_SOURCES_FILENAME:
            if not isinstance(data, (dict, list)):
                continue
            if not include_sensitive:
                data = _redact_custom_music_sources(data, root=root)
        elif fname == "aggregation_sources.json":
            if not isinstance(data, (dict, list)):
                continue
            if not include_sensitive:
                data = _redact_aggregation_sources(data, root=root)
        elif not include_sensitive:
            if fname == "settings.json" and isinstance(data, dict):
                data = _redact_settings(data, strip_machine_paths=True)
            elif fname == "netdisk_sources.json" and isinstance(data, (dict, list)):
                data = _redact_netdisk_sources(data)
            elif fname == "keyword_watches.json" and isinstance(data, (dict, list)):
                data = _redact_keyword_watches(data)
            elif fname == "automation_rules.json" and isinstance(data, (dict, list)):
                data = _redact_automation_rules(data, strip_machine_paths=True)
            elif fname == "library_playback.json" and isinstance(data, dict):
                data = _redact_library_playback(data)
        bundle["files"][fname] = data

    live_health_favs = _read_live_health_favorites(base_dir, root)
    for fname in _LIVE_JSON_FILES:
        target = _resolve_live_file(fname, base_dir)
        data = _read_json(target)
        if data is None and base_dir is None:
            data = _read_json(root / fname)
        if fname == "live-prefs.json":
            if data is None and live_health_favs:
                data = {"favorites": _dedupe_live_favorites(live_health_favs)}
            elif isinstance(data, dict):
                data = copy.deepcopy(data)
                if live_health_favs or isinstance(data.get("favorites"), list):
                    existing_favs = data.get("favorites") if isinstance(data.get("favorites"), list) else []
                    merged_favs = _dedupe_live_favorites(existing_favs, live_health_favs)
                    if merged_favs or "favorites" in data:
                        data["favorites"] = merged_favs
                elif "favorites" in data and data["favorites"] is None:
                    data["favorites"] = []
                for snap_key in ("favorite_snapshots", "recent_snapshots"):
                    if snap_key in data:
                        sanitized_snaps = _sanitize_live_snapshots(data[snap_key])
                        if sanitized_snaps:
                            data[snap_key] = sanitized_snaps
                        else:
                            data.pop(snap_key, None)
                if "recent_channels" in data:
                    if data["recent_channels"] is None:
                        data["recent_channels"] = []
                    elif isinstance(data["recent_channels"], list):
                        data["recent_channels"] = [
                            ch
                            for item in data["recent_channels"]
                            if isinstance(item, dict) and (ch := _normalize_live_recent_channel(item)) is not None
                        ]
        if data is not None:
            if not include_sensitive and fname == "live-custom-sources.json" and isinstance(data, (dict, list)):
                data = _normalize_live_custom_sources_section(data, strip_secrets=True)
            bundle["files"][fname] = data

    music_state, taste_summary = _export_music_db_snapshots(
        root,
        include_sensitive=include_sensitive,
        now_ts=float(now_ts),
    )
    if music_state is not None:
        bundle["files"][_MUSIC_LIBRARY_STATE_VIRTUAL] = music_state
    else:
        fallback_music = _read_json(root / _MUSIC_LIBRARY_STATE_VIRTUAL)
        if isinstance(fallback_music, dict):
            bundle["files"][_MUSIC_LIBRARY_STATE_VIRTUAL] = fallback_music

    if taste_summary is not None:
        bundle["files"][_MUSIC_TASTE_SUMMARY_VIRTUAL] = taste_summary
    else:
        fallback_taste = _read_json(root / _MUSIC_TASTE_SUMMARY_VIRTUAL)
        if isinstance(fallback_taste, dict):
            try:
                sanitized_fb = _sanitize_music_taste_summary(fallback_taste, strict=True)
            except ValueError:
                sanitized_fb = None
            if sanitized_fb is not None:
                bundle["files"][_MUSIC_TASTE_SUMMARY_VIRTUAL] = sanitized_fb

    hifi_sanitized = _export_hifi_audio_prefs(root, include_sensitive=include_sensitive)
    if hifi_sanitized is not None:
        bundle["files"][_HIFI_AUDIO_PREFS_VIRTUAL] = hifi_sanitized
    else:
        fallback_hifi = _read_json(root / _HIFI_AUDIO_PREFS_VIRTUAL)
        if isinstance(fallback_hifi, dict):
            try:
                bundle["files"][_HIFI_AUDIO_PREFS_VIRTUAL] = _sanitize_hifi_audio_prefs_backup(
                    fallback_hifi, strict=True
                )
            except ValueError:
                pass

    for virtual_name, exporter in (
        (_CINEMA_STATE_VIRTUAL, _export_cinema_state),
        (_EBOOK_LIBRARY_STATE_VIRTUAL, _export_ebook_library_state),
        (_COMIC_STATE_VIRTUAL, _export_comic_state),
    ):
        exported_state = exporter(root, include_sensitive=include_sensitive)
        if exported_state is not None:
            bundle["files"][virtual_name] = exported_state
        else:
            fallback_state = _read_json(root / virtual_name)
            if isinstance(fallback_state, dict):
                bundle["files"][virtual_name] = fallback_state

    tasks_snapshot, export_summary = _export_tasks_snapshot(root, include_sensitive=include_sensitive)
    if tasks_snapshot is not None:
        bundle["files"][TASKS_SNAPSHOT_FILENAME] = tasks_snapshot
    bundle["files"] = dict(sorted(bundle["files"].items()))
    bundle["export_summary"] = export_summary

    if not include_sensitive:
        validate_export_bundle(bundle)

    return bundle


def import_config_bundle(
    bundle: dict,
    base_dir: Path | None = None,
    *,
    overwrite_local_paths: bool = False,
    supported_schemas: frozenset[int] = SUPPORTED_BACKUP_SCHEMAS,
) -> dict[str, int]:
    """Restore validated configuration and virtual SQLite stores via temp staging with full rollback."""
    validated = _validate_and_normalize_bundle(bundle, supported_schemas=supported_schemas)
    has_separate_playlist_file = any(k == "music_playlist_favorites.json" for k, _ in validated)

    root = _reject_reparse_path(Path(base_dir) if base_dir is not None else app_dir(), context="配置目录")
    external_live_parents: list[Path] = []
    for fname, _data in validated:
        if fname in ("live-prefs.json", "live-custom-sources.json"):
            live_target = _reject_reparse_path(_resolve_live_file(fname, base_dir), context="直播配置文件")
            if live_target.parent != root and live_target.parent not in external_live_parents:
                external_live_parents.append(live_target.parent)
            if fname == "live-prefs.json":
                live_health_target = _reject_reparse_path(
                    _resolve_live_health_file(base_dir), context="直播收藏健康状态文件"
                )
                if live_health_target.parent != root and live_health_target.parent not in external_live_parents:
                    external_live_parents.append(live_health_target.parent)
        elif fname == _CINEMA_STATE_VIRTUAL:
            _reject_reparse_path(root / CINEMA_DB_FILENAME, context="影院状态数据库")
        elif fname in (_MUSIC_LIBRARY_STATE_VIRTUAL, _MUSIC_TASTE_SUMMARY_VIRTUAL):
            _reject_reparse_path(root / MUSIC_LIBRARY_DB_FILENAME, context="音乐状态数据库")
        elif fname == _HIFI_AUDIO_PREFS_VIRTUAL:
            _reject_reparse_path(root / HIFI_AUDIO_PREFS_FILENAME, context="HiFi 音频偏好文件")
        elif fname == _EBOOK_LIBRARY_STATE_VIRTUAL:
            _reject_reparse_path(root / EBOOK_LIBRARY_DB_FILENAME, context="电子书状态数据库")
            _reject_reparse_path(root / _CUSTOM_EBOOK_SOURCES_FILENAME, context="自定义电子书源")
            _reject_reparse_path(root / _EBOOK_SOURCE_STATE_FILENAME, context="电子书源状态文件")
        elif fname == _COMIC_STATE_VIRTUAL:
            _reject_reparse_path(root / COMIC_STATE_DB_FILENAME, context="漫画状态数据库")
        else:
            _reject_reparse_path(root / fname, context="配置文件")

    payload_bytes = len(serialize_capsule_json(bundle, compact=True).encode("utf-8"))
    required_root_bytes = _estimate_restore_required_bytes(root, validated, payload_bytes)
    check_target_disk_space(root, required_root_bytes, context="恢复目标目录")
    for ext_parent in external_live_parents:
        check_target_disk_space(
            ext_parent,
            MIN_FREE_DISK_HEADROOM_BYTES + max(4_096, payload_bytes),
            context="直播配置恢复目录",
        )

    root.mkdir(parents=True, exist_ok=True)
    _reject_reparse_path(root, context="配置目录")
    stage_dir = root / f".restore-stage.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}"
    external_temps: list[Path] = []
    staged_items: list[_StagedTarget] = []
    restored: dict[str, int] = {}
    has_vhub_sources = False
    staged_music_db_path: Path | None = None

    keep_stage = False
    try:
        stage_dir.mkdir(parents=True, exist_ok=True)
        for idx, (fname, data) in enumerate(validated):
            if fname == "settings.json" and isinstance(data, dict):
                cur = _read_json(root / fname)
                merged = dict(cur) if isinstance(cur, dict) else {}
                incoming = dict(data)
                if not overwrite_local_paths:
                    for path_key in _MACHINE_BOUND_SETTING_KEYS:
                        existing_val = merged.get(path_key)
                        if isinstance(existing_val, str) and existing_val.strip():
                            incoming.pop(path_key, None)
                merged.update(incoming)
                st_path = stage_dir / f"json_{idx}_{fname}"
                _stage_json_payload(st_path, merged)
                staged_items.append(_StagedTarget(kind="json", dst=root / fname, stage_path=st_path, section=fname))
                restored[fname] = _count_section_items(fname, data)
            elif fname == MUSIC_DOWNLOADER_PREFS_FILENAME and isinstance(data, dict):
                cur = _read_json(root / fname)
                merged = dict(cur) if isinstance(cur, dict) else {}
                incoming = dict(data)
                if not overwrite_local_paths:
                    for path_key in _MUSIC_DOWNLOADER_PATH_KEYS:
                        existing_val = merged.get(path_key)
                        if isinstance(existing_val, str) and existing_val.strip():
                            incoming.pop(path_key, None)
                        elif isinstance(incoming.get(path_key), str) and _is_private_abs_path(incoming[path_key]):
                            incoming.pop(path_key, None)
                merged.update(incoming)
                st_path = stage_dir / f"json_{idx}_{fname}"
                _stage_json_payload(st_path, merged)
                staged_items.append(_StagedTarget(kind="json", dst=root / fname, stage_path=st_path, section=fname))
                restored[fname] = _count_section_items(fname, data)
            elif fname == _CINEMA_STATE_VIRTUAL and isinstance(data, dict):
                cnt, st_db = _stage_cinema_state(root, stage_dir, data)
                if st_db is not None:
                    staged_items.append(st_db)
                restored[fname] = cnt
            elif fname == _MUSIC_LIBRARY_STATE_VIRTUAL and isinstance(data, dict):
                cnt, st_list = _stage_music_library_state(
                    root,
                    stage_dir,
                    data,
                    has_separate_playlist_file=has_separate_playlist_file,
                )
                for st_item in st_list:
                    if st_item.kind == "db" and st_item.dst == (root / MUSIC_LIBRARY_DB_FILENAME):
                        staged_music_db_path = st_item.stage_path
                staged_items.extend(st_list)
                restored[fname] = cnt
            elif fname == _MUSIC_TASTE_SUMMARY_VIRTUAL and isinstance(data, dict):
                cnt, st_db = _stage_music_taste_summary(
                    root,
                    stage_dir,
                    data,
                    existing_staged_db=staged_music_db_path,
                )
                if st_db is not None:
                    staged_music_db_path = st_db.stage_path
                    staged_items.append(st_db)
                restored[fname] = cnt
            elif fname == _HIFI_AUDIO_PREFS_VIRTUAL and isinstance(data, dict):
                cnt, st_hifi = _stage_hifi_audio_prefs(root, stage_dir, data)
                staged_items.append(st_hifi)
                restored[fname] = cnt
            elif fname == _EBOOK_LIBRARY_STATE_VIRTUAL and isinstance(data, dict):
                cnt, st_list = _stage_ebook_library_state(root, stage_dir, data)
                staged_items.extend(st_list)
                restored[fname] = cnt
            elif fname == _COMIC_STATE_VIRTUAL and isinstance(data, dict):
                cnt, st_db = _stage_comic_state(root, stage_dir, data)
                if st_db is not None:
                    staged_items.append(st_db)
                restored[fname] = cnt
            elif fname in ("live-prefs.json", "live-custom-sources.json"):
                target = _resolve_live_file(fname, base_dir)
                _reject_reparse_path(target, context="直播配置文件")
                if target.parent == root:
                    st_path = stage_dir / f"json_{idx}_{target.name}"
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    _reject_reparse_path(target.parent, context="直播配置目录")
                    st_path = target.with_name(f".{target.name}.{os.getpid()}.{threading.get_ident()}.stage.tmp")
                    _reject_reparse_path(st_path, context="临时直播配置文件")
                    external_temps.append(st_path)
                payload_to_write = data
                restored_live_favs: list[str] = []
                if fname == "live-prefs.json" and isinstance(data, dict):
                    cur_lp = _read_json(target)
                    if isinstance(cur_lp, dict):
                        merged_lp = copy.deepcopy(cur_lp)
                        incoming_lp = copy.deepcopy(data)
                        if isinstance(cur_lp.get("favorites"), list) and isinstance(incoming_lp.get("favorites"), list):
                            incoming_lp["favorites"] = _dedupe_live_favorites(
                                cur_lp["favorites"], incoming_lp["favorites"]
                            )
                        merged_lp.update(incoming_lp)
                        payload_to_write = merged_lp
                    if isinstance(data.get("favorites"), list):
                        restored_live_favs = _dedupe_live_favorites(data["favorites"])
                _stage_json_payload(st_path, payload_to_write)
                staged_items.append(_StagedTarget(kind="json", dst=target, stage_path=st_path, section=fname))
                if fname == "live-prefs.json" and restored_live_favs:
                    health_target = _resolve_live_health_file(base_dir)
                    _reject_reparse_path(health_target, context="直播收藏健康状态文件")
                    if health_target.parent == root:
                        health_st_path = stage_dir / f"json_{idx}_live-health.json"
                    else:
                        health_target.parent.mkdir(parents=True, exist_ok=True)
                        _reject_reparse_path(health_target.parent, context="直播配置目录")
                        health_st_path = health_target.with_name(
                            f".{health_target.name}.{os.getpid()}.{threading.get_ident()}.stage.tmp"
                        )
                        _reject_reparse_path(health_st_path, context="临时直播健康状态文件")
                        external_temps.append(health_st_path)
                    if _is_safe_regular_file(health_target):
                        shutil.copy2(health_target, health_st_path)
                    hstore = LiveHealthStore(health_st_path, flush_delay_sec=60.0)
                    try:
                        for fk in restored_live_favs:
                            if not hstore.is_favorite(fk):
                                hstore.toggle_favorite(fk)
                        hstore.save_atomic()
                    finally:
                        hstore.close()
                    staged_items.append(
                        _StagedTarget(kind="json", dst=health_target, stage_path=health_st_path, section=fname)
                    )
                restored[fname] = _count_section_items(fname, data)
            else:
                st_path = stage_dir / f"json_{idx}_{fname}"
                _stage_json_payload(st_path, data)
                staged_items.append(_StagedTarget(kind="json", dst=root / fname, stage_path=st_path, section=fname))
                if fname == "vhub_sources.json":
                    has_vhub_sources = True
                restored[fname] = _count_section_items(fname, data)

        if not restored:
            raise ValueError("备份文件中未识别到有效配置")

        _commit_staged_targets(staged_items, stage_dir / "_rollback")
    except _RollbackIncompleteError as exc:
        keep_stage = exc.inside_stage
        raise
    finally:
        for ext_p in external_temps:
            try:
                if not _is_reparse_or_link(ext_p):
                    ext_p.unlink(missing_ok=True)
            except OSError:
                pass
        if not keep_stage:
            shutil.rmtree(stage_dir, ignore_errors=True)

    if has_vhub_sources:
        try:
            from . import vhub_registry

            vhub_registry._invalidate_store_cache()
        except Exception:
            pass

    return restored


def inspect_backup_capsule(zip_path: str | Path) -> dict[str, Any]:
    """Inspect and validate a backup capsule (.zip or .json) without writing to disk.

    Returns a dictionary containing ``version``, ``schema``, ``created_at``,
    ``sections`` (per-section item counts), ``section_counts``, ``total_items``, and ``export_summary``.
    """
    manifest, bundle = _load_capsule_from_path(zip_path)
    validated = _validate_and_normalize_bundle(
        bundle,
        allow_empty=True,
        supported_schemas=SUPPORTED_CAPSULE_SCHEMAS,
    )

    section_counts: dict[str, int] = {}
    for fname, data in validated:
        section_counts[fname] = _count_section_items(fname, data)

    raw_schema = bundle.get("schema")
    if raw_schema is None:
        raw_schema = bundle.get("schema_version")
    if raw_schema is None and isinstance(manifest, dict):
        raw_schema = manifest.get("schema")
        if raw_schema is None:
            raw_schema = manifest.get("schema_version")
    schema_num = int(raw_schema) if isinstance(raw_schema, int) and not isinstance(raw_schema, bool) else 1

    created_raw = (
        bundle.get("created_at")
        or bundle.get("exported_at")
        or (manifest.get("created_at") if isinstance(manifest, dict) else None)
        or (manifest.get("exported_at") if isinstance(manifest, dict) else None)
        or 0
    )
    created_at = int(_normalize_timestamp_sec(created_raw, default=0.0))

    version_str = str(
        bundle.get("version")
        or (manifest.get("version") if isinstance(manifest, dict) else "")
        or ""
    )

    raw_summary = bundle.get("export_summary")
    if not isinstance(raw_summary, dict) and isinstance(manifest, dict) and isinstance(manifest.get("export_summary"), dict):
        raw_summary = manifest["export_summary"]
    export_summary = copy.deepcopy(raw_summary) if isinstance(raw_summary, dict) else {}

    return {
        "app": str(bundle.get("app") or "COZONE"),
        "version": version_str,
        "schema": schema_num,
        "created_at": created_at,
        "exported_at": created_at,
        "redacted": bool(bundle.get("redacted", True)),
        "sections": dict(section_counts),
        "section_counts": dict(section_counts),
        "total_items": sum(section_counts.values()),
        "export_summary": export_summary,
    }


def _validate_zip_capsule_file(tmp_zip: Path) -> None:
    with zipfile.ZipFile(tmp_zip, "r") as zf:
        bad = zf.testzip()
        if bad is not None:
            raise ValueError(f"导出配置包 CRC 校验失败: {bad}")
        for info in zf.infolist():
            if _is_forbidden_artifact_name(info.filename):
                raise ValueError(f"导出配置包包含受禁止的文件: {info.filename}")


def export_migration_capsule(
    dest_path: str | Path,
    base_dir: Path | None = None,
    *,
    include_sensitive: bool = False,
) -> dict:
    """Export a portable Full Migration Capsule as a ``.zip`` archive or ``.json`` file via atomic replace."""
    dest = _reject_reparse_path(Path(dest_path), context="导出目标路径")
    bundle = export_config_bundle(base_dir=base_dir, include_sensitive=include_sensitive)
    if dest.suffix.lower() == ".zip":
        sorted_files = sorted(bundle["files"].keys())
        section_counts = {k: _count_section_items(k, bundle["files"][k]) for k in sorted_files}
        manifest = {
            "app": bundle["app"],
            "schema": bundle["schema"],
            "version": bundle["version"],
            "created_at": bundle["created_at"],
            "exported_at": bundle["exported_at"],
            "redacted": bundle["redacted"],
            "sections": sorted_files,
            "section_counts": section_counts,
            "export_summary": bundle.get("export_summary", {}),
        }
        manifest_text = serialize_capsule_json(manifest, compact=True)
        bundle_text = serialize_capsule_json(bundle, compact=True)
        # Refuse before touching ``dest`` if the capsule could not be restored later.
        uncompressed = len(manifest_text.encode("utf-8")) + len(bundle_text.encode("utf-8"))
        if uncompressed > MAX_ZIP_UNCOMPRESSED_BYTES:
            raise ValueError("导出的迁移胶囊解压体积超出恢复安全上限，已保留原有备份文件")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("manifest.json", manifest_text)
            zf.writestr("bundle.json", bundle_text)
        zip_bytes = buf.getvalue()
        existing_len = _existing_file_and_sidecars_bytes(dest)
        check_target_disk_space(
            dest.parent,
            MIN_FREE_DISK_HEADROOM_BYTES + len(zip_bytes) * 2 + existing_len,
            context="备份导出目录",
        )
        dest.parent.mkdir(parents=True, exist_ok=True)
        _reject_reparse_path(dest.parent, context="导出目标目录")
        _reject_reparse_path(dest, context="导出目标路径")
        _durable.atomic_export_bytes(
            dest,
            zip_bytes,
            validator=_validate_zip_capsule_file,
        )
    else:
        json_bytes = len(serialize_capsule_json(bundle, compact=True).encode("utf-8"))
        if json_bytes > MAX_ZIP_UNCOMPRESSED_BYTES:
            raise ValueError("导出的备份 JSON 文件体积超出恢复安全上限，已保留原有备份文件")
        _write_json(dest, bundle, compact_capsule=True)
    return bundle


def import_migration_capsule(
    src_path: str | Path,
    base_dir: Path | None = None,
    *,
    overwrite_local_paths: bool = False,
) -> dict[str, int]:
    """Import a Full Migration Capsule from either a ``.zip`` archive or ``.json`` bundle file."""
    _manifest, bundle = _load_capsule_from_path(src_path)
    return import_config_bundle(
        bundle,
        base_dir=base_dir,
        overwrite_local_paths=overwrite_local_paths,
        supported_schemas=SUPPORTED_CAPSULE_SCHEMAS,
    )


inspect_backup = inspect_backup_capsule
restore_backup = import_migration_capsule


def create_pre_restore_backup(app_root: Path | None = None, *, keep: int = 3) -> Path:
    """Snapshot current profile into ``<app_root>/backups/pre-restore-<YYYYMMDD-HHMMSS>.zip`` before restore."""
    root = _reject_reparse_path(Path(app_root) if app_root is not None else app_dir(), context="配置目录")
    backups_dir = _reject_reparse_path(root / "backups", context="恢复前备份目录")
    backups_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dest = backups_dir / f"pre-restore-{stamp}.zip"
    seq = 1
    while dest.exists():
        seq += 1
        dest = backups_dir / f"pre-restore-{stamp}-{seq}.zip"
    export_migration_capsule(dest, base_dir=root, include_sensitive=False)
    if keep > 0:
        snaps = sorted(
            (p for p in backups_dir.glob("pre-restore-*.zip") if p.is_file() and not _is_reparse_or_link(p)),
            key=lambda p: (p.stat().st_mtime_ns, p.name),
        )
        for old in snaps[:-keep]:
            try:
                old.unlink()
            except OSError:
                pass
    return dest


def latest_pre_restore_backup(app_root: Path | None = None) -> Path | None:
    """Return the newest ``pre-restore-*.zip`` snapshot in ``<app_root>/backups``, or None if absent."""
    root = Path(app_root) if app_root is not None else app_dir()
    backups_dir = root / "backups"
    if _is_reparse_or_link(root) or _has_reparse_ancestor(root) or _is_reparse_or_link(backups_dir) or not backups_dir.is_dir():
        return None
    snaps: list[tuple[int, str, Path]] = []
    try:
        for p in backups_dir.glob("pre-restore-*.zip"):
            if _is_reparse_or_link(p) or not p.is_file():
                continue
            try:
                snaps.append((p.stat().st_mtime_ns, p.name, p))
            except OSError:
                continue
    except OSError:
        return None
    if not snaps:
        return None
    snaps.sort(key=lambda row: (row[0], row[1]))
    return snaps[-1][2]


__all__ = [
    "BACKUP_SCHEMA",
    "COMIC_STATE_DB_FILENAME",
    "CUSTOM_MUSIC_SOURCES_FILENAME",
    "EBOOK_LIBRARY_DB_FILENAME",
    "HIFI_AUDIO_PREFS_FILENAME",
    "InsufficientDiskSpaceError",
    "MAX_ZIP_ENTRIES",
    "MAX_ZIP_UNCOMPRESSED_BYTES",
    "MIN_FREE_DISK_HEADROOM_BYTES",
    "MUSIC_DOWNLOADER_PREFS_FILENAME",
    "MUSIC_LIBRARY_DB_FILENAME",
    "SUPPORTED_BACKUP_SCHEMAS",
    "SUPPORTED_CAPSULE_SCHEMAS",
    "TASKS_READONLY_DELTA_FILENAME",
    "TASKS_SNAPSHOT_FILENAME",
    "check_target_disk_space",
    "create_pre_restore_backup",
    "export_config_bundle",
    "export_migration_capsule",
    "import_config_bundle",
    "import_migration_capsule",
    "inspect_backup",
    "inspect_backup_capsule",
    "latest_pre_restore_backup",
    "restore_backup",
    "serialize_capsule_json",
    "validate_export_bundle",
]
