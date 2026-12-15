"""Complete Redacted Configuration Capsule (v1.0 Schema 3 backup, inspection & restore)."""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
import errno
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
import threading
import time
from typing import Any
from urllib.parse import parse_qsl, quote as _url_quote, urlencode, urlsplit, urlunsplit
import zipfile

from .. import __version__
from . import durable as _durable
from . import settings as _settings
from .cinema_store import CINEMA_DB_FILENAME, CinemaStore
from .live_health import default_prefs_path as _default_live_prefs_path
from .live_sources_store import default_custom_sources_path as _default_live_custom_sources_path

BACKUP_SCHEMA = 3
SUPPORTED_BACKUP_SCHEMAS: frozenset[int] = frozenset({1, 2, 3})
SUPPORTED_CAPSULE_SCHEMAS: frozenset[int] = frozenset({1, 2, 3, 4})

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
_CINEMA_STATE_VIRTUAL = "cinema_state.json"
_MUSIC_LIBRARY_STATE_VIRTUAL = "music_library_state.json"
_EBOOK_LIBRARY_STATE_VIRTUAL = "ebook_library_state.json"
_COMIC_STATE_VIRTUAL = "comic_state.json"
_CUSTOM_EBOOK_SOURCES_FILENAME = "custom_ebook_sources.json"
_EBOOK_SOURCE_STATE_FILENAME = "ebook_source_state.json"
_USER_PLAYLISTS_PREF_KEY = "user_playlists_v1"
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
    }
)
_LOCAL_AUDIO_PATH_KEYS: frozenset[str] = frozenset(
    {"path", "local_path", "file_path", "audio_path", "lrc_path", "cover_path", "folder"}
)
_EPHEMERAL_MEDIA_KEYS: frozenset[str] = frozenset(
    {"stream_url", "play_url", "audio_url", "media_url", "signed_url", "raw_url", "headers", "cookies", "cookie"}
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


def _strip_url_secrets(
    url: str,
    *,
    strip_all_query: bool = False,
    allowed_query_keys: frozenset[str] | None = None,
    preserve_braces: bool = False,
) -> str:
    text = str(url or "").strip()
    if not text:
        return ""
    try:
        sp = urlsplit(text)
    except ValueError:
        return ""
    scheme = sp.scheme.lower()
    if scheme == "file":
        return ""
    if not scheme or not sp.netloc:
        return text if "://" not in text and "@" not in text else ""
    host = sp.hostname
    if not host:
        return ""
    try:
        port = sp.port
    except ValueError:
        return ""
    host_literal = f"[{host}]" if ":" in host and not host.startswith("[") else host
    clean_netloc = f"{host_literal}:{port}" if port is not None else host_literal
    clean_path = _MATRIX_SESSION_RE.sub("", sp.path)

    if strip_all_query or not sp.query:
        clean_query = ""
    else:
        kept: list[tuple[str, str]] = []
        for k, v in parse_qsl(sp.query, keep_blank_values=True):
            kl = k.strip().lower()
            if not kl:
                continue
            if allowed_query_keys is not None:
                if kl not in allowed_query_keys:
                    continue
            elif kl in _SENSITIVE_QUERY_KEYS or _is_sensitive_key_name(kl):
                continue
            elif _BEARER_VALUE_RE.search(v) or _JWT_RE.search(v) or _KNOWN_SECRET_PREFIX_RE.search(v):
                continue
            kept.append((k, v))
        clean_query = urlencode(kept, doseq=True, safe="{}" if preserve_braces else "")

    return urlunsplit((scheme, clean_netloc, clean_path, clean_query, ""))


def _sanitize_header_mapping(raw_headers: dict) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    for hk, hv in raw_headers.items():
        ks = str(hk or "").strip()
        kl = ks.lower()
        if not ks or kl in _EBOOK_SENSITIVE_SOURCE_KEYS or _is_sensitive_key_name(kl):
            continue
        if isinstance(hv, str) and (
            _BEARER_VALUE_RE.search(hv) or _JWT_RE.search(hv) or _KNOWN_SECRET_PREFIX_RE.search(hv)
        ):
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
            if _BEARER_VALUE_RE.search(ov) or _JWT_RE.search(ov) or _KNOWN_SECRET_PREFIX_RE.search(ov):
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
            if _BEARER_VALUE_RE.search(sv) or _JWT_RE.search(sv) or _KNOWN_SECRET_PREFIX_RE.search(sv):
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
                    if _BEARER_VALUE_RE.search(item) or _JWT_RE.search(item):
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
        if kl in ("cover_url", "pic_url", "artwork_url"):
            if isinstance(v, str) and v.strip():
                sp = urlsplit(v.strip())
                if sp.scheme.lower() in ("http", "https"):
                    out[ks] = _strip_url_secrets(v)
            continue
        if kl == "url":
            # Never keep local paths or ephemeral signed stream URLs in music track snapshots.
            continue
        out[ks] = copy.deepcopy(v)
    return out


def _redact_music_last_session(data: dict) -> dict:
    cleaned: dict[str, Any] = {}
    for k, v in data.items():
        ks = str(k or "").strip()
        kl = ks.lower()
        if not ks or kl in _LOCAL_AUDIO_PATH_KEYS or kl in _EPHEMERAL_MEDIA_KEYS or _is_sensitive_key_name(kl):
            continue
        if kl in ("queue", "tracks", "items") and isinstance(v, list):
            cleaned[ks] = [_redact_music_track_dict(item) for item in v if isinstance(item, dict)]
        elif kl in ("current", "active_track", "track") and isinstance(v, dict):
            cleaned[ks] = _redact_music_track_dict(v)
        elif kl == "cover_url" and isinstance(v, str):
            sp = urlsplit(v.strip())
            cleaned[ks] = _strip_url_secrets(v) if sp.scheme.lower() in ("http", "https") else ""
        else:
            cleaned[ks] = copy.deepcopy(v)
    return cleaned


def _redact_keyword_watches(data: dict | list) -> dict | list:
    cleaned = copy.deepcopy(data)
    rows = cleaned.get("watches") if isinstance(cleaned, dict) else (cleaned if isinstance(cleaned, list) else None)
    if isinstance(rows, list):
        for w in rows:
            if not isinstance(w, dict):
                continue
            for k in list(w.keys()):
                if _is_sensitive_key_name(k):
                    w.pop(k, None)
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


def _read_json(path: Path) -> dict | list | None:
    if _is_reparse_or_link(path) or _has_reparse_ancestor(path) or not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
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

    for fname, _data in validated:
        if fname == _CINEMA_STATE_VIRTUAL:
            db_sz = _existing_file_and_sidecars_bytes(root / CINEMA_DB_FILENAME, is_sqlite=True) if root_exists else 0
            existing_overhead += db_sz * 2 + 65_536
        elif fname == _MUSIC_LIBRARY_STATE_VIRTUAL:
            db_sz = _existing_file_and_sidecars_bytes(root / MUSIC_LIBRARY_DB_FILENAME, is_sqlite=True) if root_exists else 0
            existing_overhead += db_sz * 2 + 65_536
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


def _remove_sqlite_sidecars(db_path: Path) -> None:
    for suf in _SQLITE_SIDECAR_SUFFIXES:
        side = Path(f"{db_path}{suf}")
        if os.path.lexists(side):
            os.unlink(side)


def _seed_staged_db_from_existing(target_db: Path, staged_db: Path) -> None:
    if _is_reparse_or_link(target_db) or _has_reparse_ancestor(target_db) or not target_db.is_file():
        return
    src_conn: sqlite3.Connection | None = None
    dst_conn: sqlite3.Connection | None = None
    try:
        src_conn = _connect_sqlite_readonly(target_db)
        dst_conn = sqlite3.connect(str(staged_db), timeout=5.0)
        _sql_exec_close(dst_conn, f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
        src_conn.backup(dst_conn)
    except sqlite3.Error:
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
    try:
        os.replace(backup_path, dst)
        return
    except OSError:
        pass
    data = backup_path.read_bytes()
    with open(dst, "wb") as fh:
        fh.write(data)
        fh.flush()
        _durable._sync(fh.fileno())


def _commit_staged_targets(staged_items: list[_StagedTarget], rollback_dir: Path) -> None:
    """Atomically commit staged JSON and SQLite DB files with full rollback (including WAL/SHM sidecars)."""
    rollback_dir.mkdir(parents=True, exist_ok=True)
    committed: list[_RollbackRecord] = []
    try:
        for idx, item in enumerate(staged_items):
            dst = item.dst
            _reject_reparse_path(dst, context="恢复目标文件")
            dst.parent.mkdir(parents=True, exist_ok=True)
            _reject_reparse_path(dst.parent, context="恢复目标目录")

            if item.kind == "db":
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
    except BaseException:
        for rec in reversed(committed):
            if rec.kind == "db":
                for suf in ("", *_SQLITE_SIDECAR_SUFFIXES):
                    cur_p = Path(f"{rec.dst}{suf}")
                    try:
                        if os.path.lexists(cur_p):
                            os.unlink(cur_p)
                    except OSError:
                        pass
                for suf in ("", *_SQLITE_SIDECAR_SUFFIXES):
                    snap_p = rec.backups.get(suf)
                    cur_p = Path(f"{rec.dst}{suf}")
                    if snap_p is not None and snap_p.is_file():
                        try:
                            _restore_file_from_backup(snap_p, cur_p)
                        except OSError:
                            pass
            else:
                snap_main = rec.backups.get("")
                if snap_main is not None and snap_main.is_file():
                    try:
                        _restore_file_from_backup(snap_main, rec.dst)
                    except OSError:
                        pass
                else:
                    try:
                        if os.path.lexists(rec.dst):
                            os.unlink(rec.dst)
                    except OSError:
                        pass
                bak_p = _durable.bak_path(rec.dst)
                snap_bak = rec.backups.get(_durable.BAK_SUFFIX)
                if snap_bak is not None and snap_bak.is_file():
                    try:
                        _restore_file_from_backup(snap_bak, bak_p)
                    except OSError:
                        pass
                else:
                    try:
                        if os.path.lexists(bak_p):
                            os.unlink(bak_p)
                    except OSError:
                        pass
        raise


def _export_cinema_state(root: Path, *, include_sensitive: bool = False) -> dict | None:
    _reject_reparse_path(root, context="影院配置目录")
    db_path = root / CINEMA_DB_FILENAME
    if _is_reparse_or_link(db_path) or _has_reparse_ancestor(db_path) or not db_path.is_file():
        return None
    result: dict[str, list[dict]] = {}
    try:
        conn = _connect_sqlite_readonly(db_path)
        try:
            _sql_exec_close(conn, "BEGIN")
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
        finally:
            try:
                if conn.in_transaction:
                    conn.rollback()
            except sqlite3.Error:
                pass
            conn.close()
    except sqlite3.Error:
        return None
    if not any(result.values()):
        return None
    return result


def _stage_cinema_state(root: Path, stage_dir: Path, data: dict) -> tuple[int, _StagedTarget | None]:
    if not isinstance(data, dict):
        return 0, None
    _reject_reparse_path(root, context="影院配置目录")
    target_db = _reject_reparse_path(root / CINEMA_DB_FILENAME, context="影院状态数据库")
    db_stage_dir = stage_dir / "cinema"
    db_stage_dir.mkdir(parents=True, exist_ok=True)
    staged_db = db_stage_dir / CINEMA_DB_FILENAME
    _seed_staged_db_from_existing(target_db, staged_db)

    store = CinemaStore(base_dir=db_stage_dir)
    try:

        def _op(conn: sqlite3.Connection) -> int:
            count = 0
            with conn:
                for table, cols in _CINEMA_TABLES.items():
                    rows = data.get(table)
                    if not isinstance(rows, list) or not rows:
                        continue
                    placeholders = ", ".join("?" for _ in cols)
                    sql = f"INSERT OR REPLACE INTO {table} ({', '.join(cols)}) VALUES ({placeholders})"
                    for row in rows:
                        if not isinstance(row, dict) or not row.get("item_key"):
                            continue
                        rec = dict(row)
                        for uk in ("poster_url", "detail_url", "episode_url"):
                            if isinstance(rec.get(uk), str) and rec[uk]:
                                rec[uk] = _strip_url_secrets(rec[uk])
                        vals = [rec.get(c) for c in cols]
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
    _reject_reparse_path(root, context="影院配置目录")
    root.mkdir(parents=True, exist_ok=True)
    stage_dir = root / f".restore-stage.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}"
    try:
        count, staged = _stage_cinema_state(root, stage_dir, data)
        if staged is not None:
            _commit_staged_targets([staged], stage_dir / "_rollback")
        return count
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)


def _sanitize_playlist_dict(raw: dict) -> dict | None:
    if not isinstance(raw, dict):
        return None
    cleaned: dict[str, Any] = {}
    for k, v in raw.items():
        ks = str(k or "").strip()
        kl = ks.lower()
        if not ks or kl in _LOCAL_AUDIO_PATH_KEYS or kl in _EPHEMERAL_MEDIA_KEYS or _is_sensitive_key_name(kl):
            continue
        if kl in ("tracks", "items", "songs") and isinstance(v, list):
            cleaned[ks] = [_redact_music_track_dict(t) for t in v if isinstance(t, dict)]
        elif kl == "cover_url" and isinstance(v, str) and v.strip():
            sp = urlsplit(v.strip())
            cleaned[ks] = _strip_url_secrets(v) if sp.scheme.lower() in ("http", "https") else ""
        else:
            cleaned[ks] = copy.deepcopy(v)
    return cleaned if cleaned else None


def _export_music_library_state(root: Path, *, include_sensitive: bool = False) -> dict | None:
    """Snapshot favorites, user playlists & quality prefs from MusicLibraryStore (excluding local raw audio files)."""
    _reject_reparse_path(root, context="音乐配置目录")
    db_path = root / MUSIC_LIBRARY_DB_FILENAME
    favorites: list[dict[str, Any]] = []
    prefs: dict[str, str] = {}
    playlists: list[dict[str, Any]] = []

    if not _is_reparse_or_link(db_path) and not _has_reparse_ancestor(db_path) and db_path.is_file():
        try:
            conn = _connect_sqlite_readonly(db_path)
            try:
                _sql_exec_close(conn, "BEGIN")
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
                    pref_rows = _sql_exec_close(conn, "SELECT key, value FROM music_prefs ORDER BY key ASC")
                except sqlite3.Error:
                    pref_rows = []
                for r in pref_rows:
                    pk = str(r["key"] or "").strip()
                    pv = str(r["value"] or "")
                    if not pk or _is_sensitive_key_name(pk):
                        continue
                    if pk in (_USER_PLAYLISTS_PREF_KEY, "user_playlists", "playlists"):
                        try:
                            pl_list = json.loads(pv)
                            if isinstance(pl_list, list):
                                for pl in pl_list:
                                    sp = _sanitize_playlist_dict(pl) if isinstance(pl, dict) else None
                                    if sp is not None:
                                        playlists.append(sp)
                        except Exception:
                            pass
                        continue
                    prefs[pk] = pv

                # Support optional dedicated user_playlists / music_playlists SQLite table if present
                try:
                    tables = {
                        str(row["name"])
                        for row in _sql_exec_close(conn, "SELECT name FROM sqlite_master WHERE type='table'")
                    }
                except sqlite3.Error:
                    tables = set()
                for tbl in ("user_playlists", "music_playlists"):
                    if tbl in tables:
                        try:
                            pl_rows = _sql_exec_close(conn, f"SELECT * FROM {tbl}")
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
                                playlists.append(sp)
            finally:
                try:
                    if conn.in_transaction:
                        conn.rollback()
                except sqlite3.Error:
                    pass
                conn.close()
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

    if not favorites and not playlists and not prefs:
        return None
    return {
        "schema": 1,
        "prefs": prefs,
        "favorites": favorites,
        "playlists": playlists,
    }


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
            if sp.get("source") in ("wy", "tx") and sp.get("kind") in ("playlist", "album") and sp.get("playlist_id"):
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
                            if not ks or _is_sensitive_key_name(ks):
                                continue
                            cur = conn.execute(
                                "INSERT OR REPLACE INTO music_prefs(key, value, updated_at) VALUES (?, ?, ?)",
                                (ks, str(pv), now),
                            )
                            cur.close()
                            op_prefs += 1
                    if custom_playlists:
                        cur = conn.execute(
                            "INSERT OR REPLACE INTO music_prefs(key, value, updated_at) VALUES (?, ?, ?)",
                            (_USER_PLAYLISTS_PREF_KEY, json.dumps(custom_playlists, ensure_ascii=False), now),
                        )
                        cur.close()
                    if isinstance(fav_rows, list):
                        for idx, entry in enumerate(fav_rows):
                            if not isinstance(entry, dict):
                                continue
                            raw_payload = entry.get("payload") if isinstance(entry.get("payload"), dict) else entry
                            clean_payload = _redact_music_track_dict(raw_payload)
                            tid = str(
                                entry.get("track_id")
                                or clean_payload.get("track_id")
                                or clean_payload.get("id")
                                or ""
                            ).strip()
                            if not tid:
                                continue
                            clean_payload["track_id"] = tid
                            fav_ts = float(entry.get("favorited_at") or (now - idx * 0.001))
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
    _reject_reparse_path(root, context="音乐配置目录")
    root.mkdir(parents=True, exist_ok=True)
    stage_dir = root / f".restore-stage.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}"
    try:
        count, staged = _stage_music_library_state(
            root,
            stage_dir,
            data,
            has_separate_playlist_file=has_separate_playlist_file,
        )
        if staged:
            _commit_staged_targets(staged, stage_dir / "_rollback")
        return count
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)


def _export_ebook_library_state(root: Path, *, include_sensitive: bool = False) -> dict | None:
    """Snapshot reading progress, bookmarks, annotations, books metadata, prefs & custom ebook sources."""
    _reject_reparse_path(root, context="电子书配置目录")
    db_path = root / EBOOK_LIBRARY_DB_FILENAME

    tables_data: dict[str, list[dict[str, Any]]] = {tbl: [] for tbl in _EBOOK_TABLES}
    reader_prefs: dict[str, str] = {}

    if not _is_reparse_or_link(db_path) and not _has_reparse_ancestor(db_path) and db_path.is_file():
        try:
            conn = _connect_sqlite_readonly(db_path)
            try:
                _sql_exec_close(conn, "BEGIN")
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
                        items.append(rec)
                    tables_data[table] = items

                try:
                    pref_rows = _sql_exec_close(conn, "SELECT key, value FROM reader_prefs ORDER BY key ASC")
                except sqlite3.Error:
                    pref_rows = []
                for pr in pref_rows:
                    pk = str(pr["key"] or "").strip()
                    pv = str(pr["value"] or "")
                    if not pk or _is_sensitive_key_name(pk):
                        continue
                    if not include_sensitive:
                        if _BEARER_VALUE_RE.search(pv) or _JWT_RE.search(pv) or _KNOWN_SECRET_PREFIX_RE.search(pv):
                            continue
                        if pv.strip().lower().startswith(("http://", "https://")):
                            pv = _strip_url_secrets(pv)
                        elif _USER_PROFILE_PREFIX_RE.match(pv) or _WINDOWS_DRIVE_PREFIX_RE.match(pv):
                            pv = _strip_user_profile_path(pv, root=root)
                    reader_prefs[pk] = pv
            finally:
                try:
                    if conn.in_transaction:
                        conn.rollback()
                except sqlite3.Error:
                    pass
                conn.close()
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
                            rec = dict(defaults)
                            for c in cols:
                                if c in row and row[c] is not None:
                                    rec[c] = row[c]
                            rec["book_id"] = bid
                            for pk in ("file_path", "cover_path"):
                                if isinstance(rec.get(pk), str) and rec[pk]:
                                    rec[pk] = _strip_user_profile_path(rec[pk], root=root)
                            for uk in ("cover_url", "source_url"):
                                if isinstance(rec.get(uk), str) and rec[uk]:
                                    rec[uk] = _strip_url_secrets(rec[uk])
                            cur = conn.execute(sql, [rec[c] for c in cols])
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
                                cur = conn.execute(
                                    "INSERT OR REPLACE INTO collections (collection_id, name, icon, sort_order, created_at) "
                                    "VALUES (?, ?, ?, ?, ?)",
                                    (
                                        cid,
                                        cname,
                                        str(row.get("icon") or "folder"),
                                        int(row.get("sort_order") or 0),
                                        float(row.get("created_at") or now),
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
                                    (cid, bid, float(row.get("added_at") or now)),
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
    _reject_reparse_path(root, context="电子书配置目录")
    root.mkdir(parents=True, exist_ok=True)
    stage_dir = root / f".restore-stage.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}"
    try:
        count, staged = _stage_ebook_library_state(root, stage_dir, data)
        if staged:
            _commit_staged_targets(staged, stage_dir / "_rollback")
        return count
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)


def _export_comic_state(root: Path, *, include_sensitive: bool = False) -> dict | None:
    """Snapshot comic shelf, reading progress & non-sensitive prefs from comic_state.db (read-only URI)."""
    _reject_reparse_path(root, context="漫画配置目录")
    db_path = root / COMIC_STATE_DB_FILENAME
    if _is_reparse_or_link(db_path) or _has_reparse_ancestor(db_path) or not db_path.is_file():
        return None
    tables_data: dict[str, list[dict[str, Any]]] = {tbl: [] for tbl in _COMIC_TABLES}
    prefs: dict[str, str] = {}
    try:
        conn = _connect_sqlite_readonly(db_path)
        try:
            _sql_exec_close(conn, "BEGIN")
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

            try:
                pref_rows = _sql_exec_close(conn, "SELECT key, value FROM prefs ORDER BY key ASC")
            except sqlite3.Error:
                pref_rows = []
            for pr in pref_rows:
                pk = str(pr["key"] or "").strip()
                pv = str(pr["value"] or "")
                if not pk or _is_sensitive_key_name(pk):
                    continue
                if not include_sensitive:
                    if _BEARER_VALUE_RE.search(pv) or _JWT_RE.search(pv) or _KNOWN_SECRET_PREFIX_RE.search(pv):
                        continue
                    if pv.strip().lower().startswith(("http://", "https://")):
                        pv = _strip_url_secrets(pv)
                    elif _USER_PROFILE_PREFIX_RE.match(pv) or _WINDOWS_DRIVE_PREFIX_RE.match(pv):
                        pv = _strip_user_profile_path(pv, root=root)
                prefs[pk] = pv
        finally:
            try:
                if conn.in_transaction:
                    conn.rollback()
            except sqlite3.Error:
                pass
            conn.close()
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
                        float(row.get("added") or now),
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
                conn.execute(
                    "INSERT OR REPLACE INTO progress(source, id, chapter, chapter_title, page, pages, mode, rtl, at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        src_k,
                        cid,
                        chap,
                        str(row.get("chapter_title") or ""),
                        int(row.get("page") or 0),
                        int(row.get("pages") or 0),
                        str(row.get("mode") or "vertical"),
                        int(bool(row.get("rtl", False))),
                        float(row.get("at") or now),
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
    _reject_reparse_path(root, context="漫画配置目录")
    root.mkdir(parents=True, exist_ok=True)
    stage_dir = root / f".restore-stage.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}"
    try:
        count, staged = _stage_comic_state(root, stage_dir, data)
        if staged is not None:
            _commit_staged_targets([staged], stage_dir / "_rollback")
        return count
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)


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
    if fname == "settings.json" and isinstance(data, dict):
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


def _validate_and_normalize_bundle(
    bundle: Any,
    *,
    allow_empty: bool = False,
    supported_schemas: frozenset[int] = SUPPORTED_BACKUP_SCHEMAS,
) -> list[tuple[str, Any]]:
    """Validate top-level and per-section JSON schemas BEFORE any file is written on disk."""
    from .legacy_names import LEGACY_APP_NAME

    if not isinstance(bundle, dict) or bundle.get("app") not in ("COZONE", LEGACY_APP_NAME):
        raise ValueError("配置备份文件无效，请选择从设置导出的备份")

    raw_schema = bundle.get("schema")
    if raw_schema is not None:
        if isinstance(raw_schema, bool) or not isinstance(raw_schema, int) or raw_schema not in supported_schemas:
            raise ValueError(f"不支持的备份配置版本: schema={raw_schema!r}")

    files = bundle.get("files")
    if not isinstance(files, dict) or (not files and not allow_empty):
        raise ValueError("备份文件中不包含任何可恢复的配置项")

    # Bidirectional secret guard: explicitly reject forbidden filenames (incl. browser_bridge.json)
    # and high-entropy bearer/token credentials BEFORE normalizing or writing any file.
    for fname in files:
        _check_safe_relative_name(fname, context="配置项")
        if _is_forbidden_artifact_name(fname):
            raise ValueError(f"备份包包含受禁止的敏感凭据文件: {fname}")
    _assert_no_high_entropy_bearer_tokens(bundle, context="备份包")

    validated: list[tuple[str, Any]] = []
    for fname, data in files.items():
        if fname not in _ALLOWED_BUNDLE_FILES:
            continue

        if fname == "settings.json":
            if not isinstance(data, dict):
                raise ValueError("settings.json 格式无效：必须是 JSON 对象")
            validated.append((fname, _redact_settings(data, strip_machine_paths=False)))
        elif fname == _CINEMA_STATE_VIRTUAL:
            if not isinstance(data, dict):
                raise ValueError("cinema_state.json 格式无效：必须是 JSON 对象")
            for tbl in _CINEMA_TABLES:
                if tbl in data and data[tbl] is not None and not isinstance(data[tbl], list):
                    raise ValueError(f"cinema_state.json 表 {tbl} 必须是数组")
                if isinstance(data.get(tbl), list) and any(not isinstance(r, dict) for r in data[tbl]):
                    raise ValueError(f"cinema_state.json 表 {tbl} 行必须是对象")
            validated.append((fname, data))
        elif fname == _MUSIC_LIBRARY_STATE_VIRTUAL:
            if not isinstance(data, dict):
                raise ValueError("music_library_state.json 格式无效：必须是 JSON 对象")
            if "favorites" in data and data["favorites"] is not None and not isinstance(data["favorites"], list):
                raise ValueError("music_library_state.json favorites 必须是数组")
            if "playlists" in data and data["playlists"] is not None and not isinstance(data["playlists"], list):
                raise ValueError("music_library_state.json playlists 必须是数组")
            if "prefs" in data and data["prefs"] is not None and not isinstance(data["prefs"], dict):
                raise ValueError("music_library_state.json prefs 必须是对象")
            validated.append((fname, data))
        elif fname == _EBOOK_LIBRARY_STATE_VIRTUAL:
            if not isinstance(data, dict):
                raise ValueError("ebook_library_state.json 格式无效：必须是 JSON 对象")
            for tbl in (*_EBOOK_TABLES.keys(), "custom_sources"):
                if tbl in data and data[tbl] is not None and not isinstance(data[tbl], list):
                    raise ValueError(f"ebook_library_state.json 表 {tbl} 必须是数组")
                if isinstance(data.get(tbl), list) and any(not isinstance(r, dict) for r in data[tbl]):
                    raise ValueError(f"ebook_library_state.json 表 {tbl} 行必须是对象")
            for map_k in ("reader_prefs", "source_enabled"):
                if map_k in data and data[map_k] is not None and not isinstance(data[map_k], dict):
                    raise ValueError(f"ebook_library_state.json {map_k} 必须是对象")
            validated.append((fname, copy.deepcopy(data)))
        elif fname == _COMIC_STATE_VIRTUAL:
            if not isinstance(data, dict):
                raise ValueError("comic_state.json 格式无效：必须是 JSON 对象")
            for tbl in _COMIC_TABLES:
                if tbl in data and data[tbl] is not None and not isinstance(data[tbl], list):
                    raise ValueError(f"comic_state.json 表 {tbl} 必须是数组")
                if isinstance(data.get(tbl), list) and any(not isinstance(r, dict) for r in data[tbl]):
                    raise ValueError(f"comic_state.json 表 {tbl} 行必须是对象")
            if "prefs" in data and data["prefs"] is not None and not isinstance(data["prefs"], dict):
                raise ValueError("comic_state.json prefs 必须是对象")
            validated.append((fname, copy.deepcopy(data)))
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
            if isinstance(data, dict) and "watches" in data and not isinstance(data["watches"], list):
                raise ValueError("keyword_watches.json watches 必须是数组")
            validated.append((fname, _redact_keyword_watches(data)))
        elif fname == "music_last_session.json":
            if not isinstance(data, dict):
                raise ValueError("music_last_session.json 格式无效：必须是 JSON 对象")
            validated.append((fname, _redact_music_last_session(data)))
        elif fname == "netdisk_sources.json":
            if not isinstance(data, (dict, list)):
                raise ValueError("netdisk_sources.json 格式无效")
            if isinstance(data, dict) and "sources" in data and not isinstance(data["sources"], list):
                raise ValueError("netdisk_sources.json sources 必须是数组")
            validated.append((fname, _redact_netdisk_sources(data)))
        elif fname == "automation_rules.json":
            if not isinstance(data, (dict, list)):
                raise ValueError("automation_rules.json 格式无效")
            if isinstance(data, dict) and "rules" in data and not isinstance(data["rules"], list):
                raise ValueError("automation_rules.json rules 必须是数组")
            validated.append((fname, _redact_automation_rules(data, strip_machine_paths=False)))
        elif fname in ("live-prefs.json", "live_prefs.json"):
            if not isinstance(data, dict):
                raise ValueError("live-prefs.json 格式无效：必须是 JSON 对象")
            validated.append(("live-prefs.json", copy.deepcopy(data)))
        elif fname in ("live-custom-sources.json", "live_custom_sources.json"):
            if not isinstance(data, (dict, list)):
                raise ValueError("live-custom-sources.json 格式无效")
            validated.append(("live-custom-sources.json", copy.deepcopy(data)))
        elif fname == "library_playback.json":
            if not isinstance(data, dict):
                raise ValueError("library_playback.json 格式无效：必须是 JSON 对象")
            validated.append((fname, copy.deepcopy(data)))
        else:
            if not isinstance(data, (dict, list)):
                raise ValueError(f"{fname} 格式无效：必须是 JSON 对象或数组")
            validated.append((fname, copy.deepcopy(data)))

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
            for info in infos:
                name = _check_safe_relative_name(info.filename, context="压缩包条目")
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
    except zipfile.BadZipFile as exc:
        raise ValueError("迁移胶囊压缩包已损坏或不是有效的 ZIP 文件") from exc

    if "bundle.json" not in raw_blobs:
        raise ValueError("迁移胶囊压缩包缺少 bundle.json")
    try:
        bundle = json.loads(raw_blobs["bundle.json"].decode("utf-8-sig"))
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

    for fname in _LIVE_JSON_FILES:
        target = _resolve_live_file(fname, base_dir)
        data = _read_json(target)
        if data is None and base_dir is None:
            data = _read_json(root / fname)
        if data is not None:
            if not include_sensitive and fname == "live-custom-sources.json" and isinstance(data, dict):
                data = copy.deepcopy(data)
                if isinstance(data.get("sources"), list):
                    for row in data["sources"]:
                        if isinstance(row, dict) and isinstance(row.get("url"), str):
                            row["url"] = _strip_url_secrets(row["url"])
            bundle["files"][fname] = data

    cinema_state = _export_cinema_state(root, include_sensitive=include_sensitive)
    if cinema_state is not None:
        bundle["files"][_CINEMA_STATE_VIRTUAL] = cinema_state
    else:
        fallback_cs = _read_json(root / _CINEMA_STATE_VIRTUAL)
        if isinstance(fallback_cs, dict):
            bundle["files"][_CINEMA_STATE_VIRTUAL] = fallback_cs

    music_lib_state = _export_music_library_state(root, include_sensitive=include_sensitive)
    if music_lib_state is not None:
        bundle["files"][_MUSIC_LIBRARY_STATE_VIRTUAL] = music_lib_state
    else:
        fallback_ms = _read_json(root / _MUSIC_LIBRARY_STATE_VIRTUAL)
        if isinstance(fallback_ms, dict):
            bundle["files"][_MUSIC_LIBRARY_STATE_VIRTUAL] = fallback_ms

    ebook_lib_state = _export_ebook_library_state(root, include_sensitive=include_sensitive)
    if ebook_lib_state is not None:
        bundle["files"][_EBOOK_LIBRARY_STATE_VIRTUAL] = ebook_lib_state
    else:
        fallback_eb = _read_json(root / _EBOOK_LIBRARY_STATE_VIRTUAL)
        if isinstance(fallback_eb, dict):
            bundle["files"][_EBOOK_LIBRARY_STATE_VIRTUAL] = fallback_eb

    comic_state = _export_comic_state(root, include_sensitive=include_sensitive)
    if comic_state is not None:
        bundle["files"][_COMIC_STATE_VIRTUAL] = comic_state
    else:
        fallback_cm = _read_json(root / _COMIC_STATE_VIRTUAL)
        if isinstance(fallback_cm, dict):
            bundle["files"][_COMIC_STATE_VIRTUAL] = fallback_cm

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
        elif fname == _CINEMA_STATE_VIRTUAL:
            _reject_reparse_path(root / CINEMA_DB_FILENAME, context="影院状态数据库")
        elif fname == _MUSIC_LIBRARY_STATE_VIRTUAL:
            _reject_reparse_path(root / MUSIC_LIBRARY_DB_FILENAME, context="音乐状态数据库")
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
                staged_items.extend(st_list)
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
                _stage_json_payload(st_path, data)
                staged_items.append(_StagedTarget(kind="json", dst=target, stage_path=st_path, section=fname))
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
    finally:
        for ext_p in external_temps:
            try:
                if not _is_reparse_or_link(ext_p):
                    ext_p.unlink(missing_ok=True)
            except OSError:
                pass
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
    if raw_schema is None and isinstance(manifest, dict):
        raw_schema = manifest.get("schema")
    schema_num = int(raw_schema) if isinstance(raw_schema, int) and not isinstance(raw_schema, bool) else 1

    created_raw = (
        bundle.get("created_at")
        or bundle.get("exported_at")
        or (manifest.get("created_at") if isinstance(manifest, dict) else None)
        or (manifest.get("exported_at") if isinstance(manifest, dict) else None)
        or 0
    )
    try:
        created_at = int(created_raw)
    except (TypeError, ValueError):
        created_at = 0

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
    if not include_sensitive:
        validate_export_bundle(bundle)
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
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("manifest.json", serialize_capsule_json(manifest, compact=True))
            zf.writestr("bundle.json", serialize_capsule_json(bundle, compact=True))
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
    "EBOOK_LIBRARY_DB_FILENAME",
    "InsufficientDiskSpaceError",
    "MAX_ZIP_ENTRIES",
    "MAX_ZIP_UNCOMPRESSED_BYTES",
    "MIN_FREE_DISK_HEADROOM_BYTES",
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
