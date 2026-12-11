"""Complete Redacted Configuration Capsule (v1.0 Schema 3 backup, inspection & restore)."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import sqlite3
import stat
import threading
import time
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
import zipfile

from .. import __version__
from . import durable as _durable
from . import settings as _settings
from .cinema_store import CINEMA_DB_FILENAME, CinemaStore
from .live_health import default_prefs_path as _default_live_prefs_path
from .live_sources_store import default_custom_sources_path as _default_live_custom_sources_path

BACKUP_SCHEMA = 3
SUPPORTED_BACKUP_SCHEMAS: frozenset[int] = frozenset({1, 2, 3})

MAX_ZIP_ENTRIES = 64
MAX_ZIP_UNCOMPRESSED_BYTES = 32 * 1024 * 1024  # 32 MiB
_STREAM_CHUNK_BYTES = 64 * 1024
_FILE_ATTR_REPARSE_POINT = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))

MUSIC_LIBRARY_DB_FILENAME = "music_library.db"
_CINEMA_STATE_VIRTUAL = "cinema_state.json"
_MUSIC_LIBRARY_STATE_VIRTUAL = "music_library_state.json"
_USER_PLAYLISTS_PREF_KEY = "user_playlists_v1"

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
        "password_vault.json",
        "cnhifi_account.bin",
        "zlib_account.bin",
        "notices.json",
        "search_history.json",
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
        "live_prefs.json",
        "live_custom_sources.json",
    )
)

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


def _strip_url_secrets(
    url: str,
    *,
    strip_all_query: bool = False,
    allowed_query_keys: frozenset[str] | None = None,
) -> str:
    text = str(url or "").strip()
    if not text:
        return ""
    try:
        sp = urlsplit(text)
    except ValueError:
        return ""
    scheme = sp.scheme.lower()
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
            kept.append((k, v))
        clean_query = urlencode(kept, doseq=True)

    return urlunsplit((scheme, clean_netloc, sp.path, clean_query, ""))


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


def _write_json(path: Path, payload: Any) -> None:
    _reject_reparse_path(path, context="写入目标")
    path.parent.mkdir(parents=True, exist_ok=True)
    _reject_reparse_path(path.parent, context="写入父目录")
    _reject_reparse_path(_durable.tmp_path(path), context="临时写入文件")
    _reject_reparse_path(_durable.bak_path(path), context="备份写入文件")
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    _durable.atomic_write_text(path, text, encoding="utf-8", keep_bak=0)


def _resolve_live_file(fname: str, base_dir: Path | None) -> Path:
    canonical = "live-prefs.json" if fname in ("live-prefs.json", "live_prefs.json") else "live-custom-sources.json"
    if base_dir is not None:
        return Path(base_dir) / canonical
    if canonical == "live-prefs.json":
        return _default_live_prefs_path()
    return _default_live_custom_sources_path()


def _export_cinema_state(root: Path, *, include_sensitive: bool = False) -> dict | None:
    _reject_reparse_path(root, context="影院配置目录")
    db_path = root / CINEMA_DB_FILENAME
    if _is_reparse_or_link(db_path) or _has_reparse_ancestor(db_path) or not db_path.is_file():
        return None
    result: dict[str, list[dict]] = {}
    try:
        conn = sqlite3.connect(str(db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=5000")
            for table, cols in _CINEMA_TABLES.items():
                try:
                    rows = conn.execute(f"SELECT {', '.join(cols)} FROM {table}").fetchall()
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
            conn.close()
    except sqlite3.Error:
        return None
    if not any(result.values()):
        return None
    return result


def _import_cinema_state(root: Path, data: dict) -> int:
    if not isinstance(data, dict):
        return 0
    _reject_reparse_path(root, context="影院配置目录")
    _reject_reparse_path(root / CINEMA_DB_FILENAME, context="影院状态数据库")
    store = CinemaStore(base_dir=root)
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
        if callable(run_locked):
            return int(run_locked(_op))
        return _op(store._connect())
    finally:
        store.close()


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
            conn = sqlite3.connect(str(db_path), timeout=5.0)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("PRAGMA busy_timeout=5000")
                try:
                    fav_rows = conn.execute(
                        "SELECT track_id, payload_json, favorited_at FROM music_favorites ORDER BY favorited_at DESC"
                    ).fetchall()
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
                    pref_rows = conn.execute("SELECT key, value FROM music_prefs").fetchall()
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
                        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                    }
                except sqlite3.Error:
                    tables = set()
                for tbl in ("user_playlists", "music_playlists"):
                    if tbl in tables:
                        try:
                            pl_rows = conn.execute(f"SELECT * FROM {tbl}").fetchall()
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


def _import_music_library_state(root: Path, data: dict, *, has_separate_playlist_file: bool = False) -> int:
    if not isinstance(data, dict):
        return 0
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
    _reject_reparse_path(root / MUSIC_LIBRARY_DB_FILENAME, context="音乐状态数据库")
    store = MusicLibraryStore(root / MUSIC_LIBRARY_DB_FILENAME)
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

    if pf_compatible and not has_separate_playlist_file:
        pf_path = root / "music_playlist_favorites.json"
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
        _write_json(pf_path, {"schema": _PF_SCHEMA, "favorites": merged_list})

    total = restored_favs + restored_playlists
    return total if total > 0 else restored_prefs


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


def _validate_and_normalize_bundle(bundle: Any, *, allow_empty: bool = False) -> list[tuple[str, Any]]:
    """Validate top-level and per-section JSON schemas BEFORE any file is written on disk."""
    from .legacy_names import LEGACY_APP_NAME

    if not isinstance(bundle, dict) or bundle.get("app") not in ("COZONE", LEGACY_APP_NAME):
        raise ValueError("配置备份文件无效，请选择从设置导出的备份")

    raw_schema = bundle.get("schema")
    if raw_schema is not None:
        if isinstance(raw_schema, bool) or not isinstance(raw_schema, int) or raw_schema not in SUPPORTED_BACKUP_SCHEMAS:
            raise ValueError(f"不支持的备份配置版本: schema={raw_schema!r}")

    files = bundle.get("files")
    if not isinstance(files, dict) or (not files and not allow_empty):
        raise ValueError("备份文件中不包含任何可恢复的配置项")

    validated: list[tuple[str, Any]] = []
    for fname, data in files.items():
        _check_safe_relative_name(fname, context="配置项")
        if _is_forbidden_artifact_name(fname):
            raise ValueError(f"备份包包含受禁止的敏感凭据文件: {fname}")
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
                if info.filename in ("manifest.json", "bundle.json"):
                    raw_blobs[info.filename] = b"".join(chunks)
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
    """Export settings, sources, Live TV, Cinema, Vhub overrides/sources, Music favorites/playlists/session & watches."""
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

    return bundle


def import_config_bundle(
    bundle: dict,
    base_dir: Path | None = None,
    *,
    overwrite_local_paths: bool = False,
) -> dict[str, int]:
    """Restore validated configuration, Live TV, Cinema, Vhub, Music, and Watch files from a backup bundle."""
    validated = _validate_and_normalize_bundle(bundle)
    has_separate_playlist_file = any(k == "music_playlist_favorites.json" for k, _ in validated)

    root = _reject_reparse_path(Path(base_dir) if base_dir is not None else app_dir(), context="配置目录")
    restored: dict[str, int] = {}
    for fname, data in validated:
        if fname in ("live-prefs.json", "live-custom-sources.json"):
            _reject_reparse_path(_resolve_live_file(fname, base_dir), context="直播配置文件")
        elif fname == _CINEMA_STATE_VIRTUAL:
            _reject_reparse_path(root / CINEMA_DB_FILENAME, context="影院状态数据库")
        elif fname == _MUSIC_LIBRARY_STATE_VIRTUAL:
            _reject_reparse_path(root / MUSIC_LIBRARY_DB_FILENAME, context="音乐状态数据库")
        else:
            _reject_reparse_path(root / fname, context="配置文件")
    for fname, data in validated:
        if fname == "settings.json" and isinstance(data, dict):
            # Merge into existing settings so destination machine's local out_dir/bt_dir aren't wiped blindly
            cur = _read_json(root / fname)
            merged = dict(cur) if isinstance(cur, dict) else {}
            incoming = dict(data)
            if not overwrite_local_paths:
                for path_key in _MACHINE_BOUND_SETTING_KEYS:
                    existing_val = merged.get(path_key)
                    if isinstance(existing_val, str) and existing_val.strip():
                        incoming.pop(path_key, None)
            merged.update(incoming)
            _write_json(root / fname, merged)
            restored[fname] = _count_section_items(fname, data)
        elif fname == _CINEMA_STATE_VIRTUAL and isinstance(data, dict):
            restored[fname] = _import_cinema_state(root, data)
        elif fname == _MUSIC_LIBRARY_STATE_VIRTUAL and isinstance(data, dict):
            restored[fname] = _import_music_library_state(
                root,
                data,
                has_separate_playlist_file=has_separate_playlist_file,
            )
        elif fname in ("live-prefs.json", "live-custom-sources.json"):
            target = _resolve_live_file(fname, base_dir)
            _write_json(target, data)
            restored[fname] = _count_section_items(fname, data)
        else:
            _write_json(root / fname, data)
            if fname == "vhub_sources.json":
                try:
                    from . import vhub_registry

                    vhub_registry._invalidate_store_cache()
                except Exception:
                    pass
            restored[fname] = _count_section_items(fname, data)

    if not restored:
        raise ValueError("备份文件中未识别到有效配置")
    return restored


def inspect_backup_capsule(zip_path: str | Path) -> dict[str, Any]:
    """Inspect and validate a backup capsule (.zip or .json) without writing to disk.

    Returns a dictionary containing ``version``, ``schema``, ``created_at``,
    ``sections`` (per-section item counts), ``section_counts``, and ``total_items``.
    """
    manifest, bundle = _load_capsule_from_path(zip_path)
    validated = _validate_and_normalize_bundle(bundle, allow_empty=True)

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
    }


def export_migration_capsule(
    dest_path: str | Path,
    base_dir: Path | None = None,
    *,
    include_sensitive: bool = False,
) -> dict:
    """Export a portable Full Migration Capsule as a ``.zip`` archive or ``.json`` file via atomic replace."""
    dest = _reject_reparse_path(Path(dest_path), context="导出目标路径")
    bundle = export_config_bundle(base_dir=base_dir, include_sensitive=include_sensitive)
    dest.parent.mkdir(parents=True, exist_ok=True)
    _reject_reparse_path(dest.parent, context="导出目标目录")
    if dest.suffix.lower() == ".zip":
        section_counts = {k: _count_section_items(k, v) for k, v in bundle["files"].items()}
        manifest = {
            "app": bundle["app"],
            "schema": bundle["schema"],
            "version": bundle["version"],
            "created_at": bundle["created_at"],
            "exported_at": bundle["exported_at"],
            "redacted": bundle["redacted"],
            "sections": sorted(bundle["files"].keys()),
            "section_counts": section_counts,
        }
        tmp = dest.with_name(f"{dest.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        _reject_reparse_path(tmp, context="临时导出文件")
        try:
            with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
                zf.writestr("bundle.json", json.dumps(bundle, ensure_ascii=False, indent=2))
            _reject_reparse_path(dest, context="导出目标路径")
            os.replace(tmp, dest)
        except Exception:
            try:
                if not _is_reparse_or_link(tmp):
                    tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise
    else:
        _write_json(dest, bundle)
    return bundle


def import_migration_capsule(
    src_path: str | Path,
    base_dir: Path | None = None,
    *,
    overwrite_local_paths: bool = False,
) -> dict[str, int]:
    """Import a Full Migration Capsule from either a ``.zip`` archive or ``.json`` bundle file."""
    _manifest, bundle = _load_capsule_from_path(src_path)
    return import_config_bundle(bundle, base_dir=base_dir, overwrite_local_paths=overwrite_local_paths)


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
    "MAX_ZIP_ENTRIES",
    "MAX_ZIP_UNCOMPRESSED_BYTES",
    "MUSIC_LIBRARY_DB_FILENAME",
    "SUPPORTED_BACKUP_SCHEMAS",
    "create_pre_restore_backup",
    "export_config_bundle",
    "export_migration_capsule",
    "import_config_bundle",
    "import_migration_capsule",
    "inspect_backup_capsule",
    "latest_pre_restore_backup",
]
