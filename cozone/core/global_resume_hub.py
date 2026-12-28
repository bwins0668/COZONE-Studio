"""Read-only, zero-side-effect cross-workspace resume aggregator for Cinema, Ebook, Music & Live."""
from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import sqlite3
import sys
import threading
import time
from typing import Any, Callable

from . import legacy_names as _legacy_names
from . import settings as _settings

CINEMA_DB_FILENAME = "cinema_state.db"
EBOOK_DB_FILENAME = "ebook_library.db"
MUSIC_SESSION_FILENAME = "music_last_session.json"
MUSIC_DB_FILENAME = "music_library.db"
LIVE_PREFS_FILENAME = "live-prefs.json"

DEFAULT_SQLITE_BUSY_TIMEOUT_MS = 1500
DEFAULT_CACHE_TTL_S = 5.0
ACCIDENTAL_VIDEO_MIN_POSITION_MS = 15_000
ACCIDENTAL_VIDEO_MIN_PROGRESS_PCT = 2.0
_MAX_JSON_BYTES = 4 * 1024 * 1024
_SQLITE_MAGIC = b"SQLite format 3\x00"

PUBLIC_RESUME_WORKSPACES: frozenset[str] = frozenset({"cinema", "ebook", "music", "live"})
_WORKSPACE_LABELS: dict[str, str] = {
    "cinema": "影院",
    "ebook": "电子书",
    "music": "音乐",
    "live": "直播",
}
_WORKSPACE_ICONS: dict[str, str] = {
    "cinema": "film",
    "ebook": "book",
    "music": "music",
    "live": "tv",
}
_WORKSPACE_TIE_RANK: dict[str, int] = {
    "cinema": 0,
    "ebook": 1,
    "music": 2,
    "live": 3,
}

# Privacy boundary: dedicated private portals MUST NEVER be read or exposed on main shell surfaces.
_FORBIDDEN_DB_FILENAMES: frozenset[str] = frozenset(
    {
        "comic_state.db",
        "javdb.db",
        "javdb_state.db",
        "vhub.db",
        "vhub_state.db",
        "db_portal.db",
    }
)
_FORBIDDEN_PORTAL_IDS: frozenset[str] = frozenset(
    {
        "comic",
        "comic_state",
        "javdb",
        "vhub",
        "missav",
        "db_portal",
        "portal",
    }
)
_FORBIDDEN_PORTAL_SUBSTRINGS: tuple[str, ...] = (
    "comic_state",
    "javdb",
    "vhub",
    "missav",
    "jable",
    "supjav",
    "18comic",
    "jmcomic",
    "nhentai",
    "db_portal",
)

_BUILTIN_LIVE_CHANNEL_MAP: dict[str, tuple[str, str, str, str]] | None = None
_BUILTIN_LIVE_CHANNEL_SPECS: dict[str, dict[str, Any]] | None = None
_MAX_LIVE_BACKUP_URLS = 16


def _finite_float(value: object, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    try:
        res = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return default
    return res if math.isfinite(res) else default


def _positive_finite_float(*values: object) -> float:
    for val in values:
        if val is None or isinstance(val, bool):
            continue
        num = _finite_float(val, 0.0)
        if num > 0.0:
            return num
    return 0.0


def _safe_int(value: object, default: int = 0) -> int:
    return int(_finite_float(value, float(default)))


def _clean_text(value: object, *, max_len: int = 160) -> str:
    txt = " ".join(str(value or "").split())
    return txt[:max_len] if len(txt) > max_len else txt


def _clean_str_field(value: object, *, max_len: int = 160) -> str:
    if not isinstance(value, str):
        return ""
    return _clean_text(value, max_len=max_len)


def _clone_json_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _clone_json_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clone_json_value(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_clone_json_value(v) for v in value)
    return value


def _clean_live_url(value: object, *, max_len: int = 2048) -> str:
    if not isinstance(value, str):
        return ""
    raw = value.strip()
    if not raw or len(raw) > max_len:
        return ""
    try:
        from . import live_catalog as _lc

        return _lc.validate_public_http_url(raw, resolve_dns=False)
    except (ImportError, ValueError, TypeError):
        return ""


def _is_youtube_live_url(url: str) -> bool:
    if not url:
        return False
    try:
        from .live_youtube_resolver import is_youtube_live_url

        return bool(is_youtube_live_url(url))
    except (ImportError, ValueError, TypeError):
        return False


def _normalize_live_source_type(raw_source_type: str, stream_url: str) -> tuple[str, bool]:
    """Normalize a Live channel source_type in memory.

    Returns ``(source_type, is_retired_official_web)``.
    """
    st = raw_source_type.strip().lower()
    if st in {"hls", "stream", "youtube_live"}:
        return st, False
    if st == "official_web":
        if stream_url and _is_youtube_live_url(stream_url):
            return "youtube_live", False
        return "", True
    if not stream_url:
        return "", False
    if _is_youtube_live_url(stream_url):
        return "youtube_live", False
    if ".m3u8" in stream_url.lower():
        return "hls", False
    return "stream", False


def _extract_backup_urls(
    *sources: object,
    primary_url: str = "",
    max_items: int = _MAX_LIVE_BACKUP_URLS,
) -> tuple[list[str], bool]:
    """Extract ordered, deduplicated public HTTP(S) backup URLs.

    Returns ``(urls, had_private_marker)``.
    """
    out: list[str] = []
    seen: set[str] = set()
    if primary_url:
        seen.add(primary_url)
    for src in sources:
        if isinstance(src, str):
            candidates: list[object] = [src]
        elif isinstance(src, (list, tuple)):
            candidates = list(src)
        else:
            continue
        for item in candidates:
            raw_u: object = item
            if isinstance(item, dict):
                raw_u = item.get("url") or item.get("stream_url")
            if not isinstance(raw_u, str):
                continue
            if _contains_private_portal_marker(raw_u):
                return [], True
            clean_u = _clean_live_url(raw_u)
            if not clean_u or clean_u in seen:
                continue
            seen.add(clean_u)
            out.append(clean_u)
            if len(out) >= max_items:
                return out, False
    return out, False


def format_duration_seconds(seconds: float) -> str:
    """Format non-negative duration in seconds as ``MM:SS`` or ``H:MM:SS``."""
    total = max(0, int(round(_finite_float(seconds, 0.0))))
    hrs, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def _format_percent(pct: float) -> str:
    clamped = max(0.0, min(100.0, _finite_float(pct, 0.0)))
    if abs(clamped - round(clamped)) < 0.05:
        return f"{int(round(clamped))}%"
    return f"{clamped:.1f}%"


def _contains_private_portal_marker(*values: object) -> bool:
    for val in values:
        if val is None:
            continue
        low = str(val).strip().lower()
        if not low:
            continue
        if low in _FORBIDDEN_PORTAL_IDS:
            return True
        if any(tok in low for tok in _FORBIDDEN_PORTAL_SUBSTRINGS):
            return True
    return False


def _payload_privacy_values(payload: dict[str, Any]) -> list[object]:
    vals: list[object] = [
        payload.get("source_id"),
        payload.get("source_key"),
        payload.get("provider_id"),
        payload.get("provider"),
        payload.get("source"),
        payload.get("channel_key"),
        payload.get("channel_id"),
        payload.get("active_line_key"),
        payload.get("channel_name"),
        payload.get("group"),
        payload.get("detail_url"),
        payload.get("episode_url"),
        payload.get("source_url"),
        payload.get("stream_url"),
        payload.get("url"),
        payload.get("logo"),
        payload.get("referrer"),
    ]
    backups = payload.get("backup_urls")
    if isinstance(backups, (list, tuple)):
        vals.extend(backups)
    elif isinstance(backups, str):
        vals.append(backups)
    lwc = payload.get("last_watched_channel")
    if isinstance(lwc, dict):
        for k in (
            "key",
            "active_line_key",
            "name",
            "provider",
            "group",
            "source_key",
            "source_id",
            "url",
            "stream_url",
            "logo",
            "tvg_id",
            "referrer",
        ):
            vals.append(lwc.get(k))
        lwc_backups = lwc.get("backup_urls")
        if isinstance(lwc_backups, (list, tuple)):
            vals.extend(lwc_backups)
        elif isinstance(lwc_backups, str):
            vals.append(lwc_backups)
    elif isinstance(lwc, str):
        vals.append(lwc)
    return vals


def is_private_portal_entry(entry_or_mapping: object) -> bool:
    """Return True if an entry or dict belongs to or references any private portal."""
    if entry_or_mapping is None:
        return True
    if isinstance(entry_or_mapping, ResumeEntry):
        ws = entry_or_mapping.workspace.strip().lower()
        if ws not in PUBLIC_RESUME_WORKSPACES:
            return True
        payload = entry_or_mapping.payload if isinstance(entry_or_mapping.payload, dict) else {}
        return _contains_private_portal_marker(
            ws,
            entry_or_mapping.item_id,
            entry_or_mapping.title,
            entry_or_mapping.subtitle,
            *_payload_privacy_values(payload),
        )
    if isinstance(entry_or_mapping, dict):
        ws = str(entry_or_mapping.get("workspace") or "").strip().lower()
        if ws not in PUBLIC_RESUME_WORKSPACES:
            return True
        payload = entry_or_mapping.get("payload")
        p_dict = payload if isinstance(payload, dict) else {}
        return _contains_private_portal_marker(
            ws,
            entry_or_mapping.get("item_id"),
            entry_or_mapping.get("title"),
            entry_or_mapping.get("subtitle"),
            entry_or_mapping.get("source_id"),
            *_payload_privacy_values(p_dict),
        )
    return True


@dataclass(frozen=True)
class ResumeEntry:
    """Immutable cross-workspace resume descriptor for top OmniBar & MiniPill."""

    workspace: str
    item_id: str
    title: str
    subtitle: str
    progress_label: str
    position_value: float
    updated_at: float
    payload: dict[str, Any] = field(default_factory=dict)

    @property
    def workspace_label(self) -> str:
        return _WORKSPACE_LABELS.get(self.workspace, "工作区")

    @property
    def icon_name(self) -> str:
        return _WORKSPACE_ICONS.get(self.workspace, "play")

    def chip_label(self, *, max_title_chars: int = 16) -> str:
        short_title = self.title if len(self.title) <= max_title_chars else f"{self.title[:max_title_chars - 1]}…"
        parts = [self.workspace_label, short_title]
        if self.progress_label:
            parts.append(self.progress_label)
        return " · ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "workspace": self.workspace,
            "item_id": self.item_id,
            "title": self.title,
            "subtitle": self.subtitle,
            "progress_label": self.progress_label,
            "position_value": float(self.position_value),
            "updated_at": float(self.updated_at),
            "payload": _clone_json_value(self.payload),
        }


def is_accidental_video_click(entry: ResumeEntry) -> bool:
    """Return True if a non-explicit video entry looks like an accidental sub-2% click (<15s and <2%)."""
    if not isinstance(entry, ResumeEntry):
        return False
    if entry.workspace != "cinema":
        return False
    payload = entry.payload if isinstance(entry.payload, dict) else {}
    if payload.get("explicit") or payload.get("explicit_resume") or payload.get("pinned") or payload.get("manual"):
        return False
    if "position_ms" in payload and payload.get("position_ms") is not None:
        pos_ms = max(0.0, _finite_float(payload.get("position_ms"), 0.0))
    elif "position_s" in payload and payload.get("position_s") is not None:
        pos_ms = max(0.0, _finite_float(payload.get("position_s"), 0.0) * 1000.0)
    else:
        pos_ms = max(0.0, _finite_float(entry.position_value, 0.0) * 1000.0)
    if pos_ms >= ACCIDENTAL_VIDEO_MIN_POSITION_MS:
        return False
    if "progress_pct" in payload and payload.get("progress_pct") is not None:
        pct = max(0.0, min(100.0, _finite_float(payload.get("progress_pct"), 0.0)))
    else:
        if "duration_ms" in payload and payload.get("duration_ms") is not None:
            dur_ms = max(0.0, _finite_float(payload.get("duration_ms"), 0.0))
        elif "duration_s" in payload and payload.get("duration_s") is not None:
            dur_ms = max(0.0, _finite_float(payload.get("duration_s"), 0.0) * 1000.0)
        else:
            dur_ms = 0.0
        pct = (pos_ms / dur_ms) * 100.0 if dur_ms > 0.0 else 0.0
    return pct < ACCIDENTAL_VIDEO_MIN_PROGRESS_PCT


def _select_top_resume_entries(
    entries: tuple[ResumeEntry, ...] | list[ResumeEntry],
    *,
    limit: int,
    per_workspace_limit: int,
) -> list[ResumeEntry]:
    cap = max(0, int(limit))
    if cap == 0 or not entries:
        return []
    ws_cap = max(1, min(12, int(per_workspace_limit)))
    meaningful: list[ResumeEntry] = []
    accidental: list[ResumeEntry] = []
    ws_meaningful_counts: dict[str, int] = {}
    ws_accidental_counts: dict[str, int] = {}
    for entry in entries:
        if entry.workspace not in PUBLIC_RESUME_WORKSPACES or not entry.title or is_private_portal_entry(entry):
            continue
        if is_accidental_video_click(entry):
            c = ws_accidental_counts.get(entry.workspace, 0)
            if c < ws_cap:
                ws_accidental_counts[entry.workspace] = c + 1
                accidental.append(entry)
        else:
            c = ws_meaningful_counts.get(entry.workspace, 0)
            if c < ws_cap:
                ws_meaningful_counts[entry.workspace] = c + 1
                meaningful.append(entry)
    if meaningful:
        return meaningful[:cap]
    return accidental[:cap]


def _has_valid_sqlite_header(db_path: Path) -> bool:
    try:
        if not db_path.is_file():
            return False
        st = db_path.stat()
        if st.st_size < 100:
            return False
        with db_path.open("rb") as fh:
            return fh.read(16) == _SQLITE_MAGIC
    except OSError:
        return False


def _open_readonly_sqlite_uri(db_path: Path, *, busy_timeout_ms: int = DEFAULT_SQLITE_BUSY_TIMEOUT_MS) -> sqlite3.Connection:
    resolved = db_path.resolve()
    uri = f"{resolved.as_uri()}?mode=ro"
    timeout_s = max(0.1, float(busy_timeout_ms) / 1000.0)
    conn = sqlite3.connect(uri, uri=True, timeout=timeout_s, check_same_thread=False)
    try:
        conn.row_factory = sqlite3.Row
        with contextlib.closing(conn.execute(f"PRAGMA busy_timeout={max(100, int(busy_timeout_ms))}")) as _cur:
            pass
        with contextlib.closing(conn.execute("PRAGMA query_only=ON")) as _cur:
            pass
    except BaseException:
        try:
            conn.close()
        except Exception:
            pass
        raise
    return conn


def _query_readonly_sqlite(
    db_path: Path,
    fn: Callable[[sqlite3.Connection], list[ResumeEntry]],
    *,
    busy_timeout_ms: int = DEFAULT_SQLITE_BUSY_TIMEOUT_MS,
    errors: list[bool] | None = None,
) -> list[ResumeEntry]:
    if db_path.name.lower() in _FORBIDDEN_DB_FILENAMES:
        return []
    try:
        exists = db_path.is_file()
    except OSError:
        if errors is not None:
            errors.append(True)
        return []
    if not exists:
        return []
    if not _has_valid_sqlite_header(db_path):
        if errors is not None:
            errors.append(True)
        return []
    conn: sqlite3.Connection | None = None
    try:
        conn = _open_readonly_sqlite_uri(db_path, busy_timeout_ms=busy_timeout_ms)
        return fn(conn)
    except (sqlite3.Error, OSError, ValueError, TypeError, LookupError):
        if errors is not None:
            errors.append(True)
        return []
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    with contextlib.closing(
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? LIMIT 1",
            (table_name,),
        )
    ) as cur:
        if cur.fetchone() is None:
            return set()
    with contextlib.closing(conn.execute(f"PRAGMA table_info({table_name})")) as cur:
        return {str(row["name"]) for row in cur.fetchall() if row["name"]}


def _read_bounded_json_dict(
    path: Path,
    *,
    errors: list[bool] | None = None,
) -> tuple[dict[str, Any] | None, float]:
    try:
        if not path.is_file():
            return None, 0.0
        st = path.stat()
        if st.st_size <= 0 or st.st_size > _MAX_JSON_BYTES:
            if errors is not None:
                errors.append(True)
            return None, 0.0
        raw = path.read_bytes()
        data = json.loads(raw.decode("utf-8-sig"))
        if not isinstance(data, dict):
            if errors is not None:
                errors.append(True)
            return None, 0.0
        return data, _finite_float(st.st_mtime, 0.0)
    except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
        if errors is not None:
            errors.append(True)
        return None, 0.0


def _parse_authors_json(raw: object) -> str:
    if isinstance(raw, str) and raw.strip():
        txt = raw.strip()
        if txt.startswith("["):
            try:
                parsed = json.loads(txt)
                if isinstance(parsed, list):
                    names = [_clean_text(x, max_len=48) for x in parsed if _clean_text(x, max_len=48)]
                    if names:
                        return "、".join(names[:2])
            except (ValueError, TypeError):
                pass
        else:
            return _clean_text(txt, max_len=48)
    return ""


def _builtin_live_channel_specs() -> dict[str, dict[str, Any]]:
    global _BUILTIN_LIVE_CHANNEL_SPECS
    if _BUILTIN_LIVE_CHANNEL_SPECS is not None:
        return _BUILTIN_LIVE_CHANNEL_SPECS
    specs: dict[str, dict[str, Any]] = {}
    try:
        from . import live_catalog as _lc

        groups = [
            getattr(_lc, "FEATURED_LIVE_CHANNELS", ()),
            getattr(_lc, "MAINLAND_VERIFIED_CHANNELS", ()),
            getattr(_lc, "RADIO_COMPANION_CHANNELS", ()),
        ]
        regional = getattr(_lc, "REGIONAL_VERIFIED_CHANNELS", {})
        if isinstance(regional, dict):
            groups.extend(regional.values())
        elif isinstance(regional, (tuple, list)):
            groups.append(regional)
        for group in groups:
            for ch in group:
                key = _clean_str_field(getattr(ch, "key", ""), max_len=160)
                name = _clean_str_field(getattr(ch, "name", ""), max_len=120)
                if not key or not name or key in specs:
                    continue
                raw_url = _clean_live_url(getattr(ch, "url", ""))
                raw_st = _clean_str_field(getattr(ch, "source_type", ""), max_len=24)
                st, retired = _normalize_live_source_type(raw_st, raw_url)
                if retired:
                    continue
                backups, had_priv = _extract_backup_urls(getattr(ch, "backup_urls", ()), primary_url=raw_url)
                if had_priv:
                    continue
                specs[key] = {
                    "key": key,
                    "name": name,
                    "provider": _clean_str_field(getattr(ch, "provider", ""), max_len=80),
                    "country": _clean_str_field(getattr(ch, "country", ""), max_len=48),
                    "language": _clean_str_field(getattr(ch, "language", ""), max_len=48),
                    "category": _clean_str_field(getattr(ch, "category", ""), max_len=48),
                    "url": raw_url,
                    "backup_urls": backups,
                    "source_type": st,
                    "logo": _clean_live_url(getattr(ch, "logo", ""), max_len=1024),
                    "group": _clean_str_field(getattr(ch, "group", ""), max_len=120),
                    "tvg_id": _clean_str_field(getattr(ch, "tvg_id", ""), max_len=120),
                    "referrer": _clean_live_url(getattr(ch, "referrer", ""), max_len=1024),
                    "user_agent": _clean_str_field(getattr(ch, "user_agent", ""), max_len=256),
                }
    except (ImportError, AttributeError, TypeError, ValueError):
        pass
    _BUILTIN_LIVE_CHANNEL_SPECS = specs
    return specs


def _builtin_live_channels() -> dict[str, tuple[str, str, str, str]]:
    global _BUILTIN_LIVE_CHANNEL_MAP
    if _BUILTIN_LIVE_CHANNEL_MAP is not None:
        return _BUILTIN_LIVE_CHANNEL_MAP
    mapping: dict[str, tuple[str, str, str, str]] = {}
    for key, spec in _builtin_live_channel_specs().items():
        mapping[key] = (
            _clean_text(spec.get("name"), max_len=80),
            _clean_text(spec.get("country"), max_len=32),
            _clean_text(spec.get("category"), max_len=32),
            _clean_text(spec.get("provider"), max_len=48),
        )
    _BUILTIN_LIVE_CHANNEL_MAP = mapping
    return mapping


def _resolve_default_app_dir() -> Path:
    app_dir_fn = getattr(_settings, "app_dir", None)
    if callable(app_dir_fn):
        if getattr(app_dir_fn, "__module__", "") != "cozone.core.settings" or getattr(app_dir_fn, "__name__", "") != "app_dir":
            return Path(app_dir_fn())
    return _legacy_names.profile_directory()


def _resolve_default_local_dir() -> Path:
    local_env = os.environ.get("LOCALAPPDATA", "").strip()
    if local_env:
        return Path(local_env).absolute() / _legacy_names.PRODUCT_NAME
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / _legacy_names.PRODUCT_NAME
    return Path.home() / "AppData" / "Local" / _legacy_names.PRODUCT_NAME


class GlobalResumeHub:
    """Read-only, zero-side-effect aggregator of recent progress across public Studio workspaces."""

    _DEFAULT_CACHE_PER_WS_LIMIT = 6
    _MAX_RECORDED_PER_SCOPE = 32
    _MAX_SCOPES = 16

    def __init__(
        self,
        app_data_dir: Path | str | None = None,
        *,
        local_data_dir: Path | str | None = None,
        busy_timeout_ms: int = DEFAULT_SQLITE_BUSY_TIMEOUT_MS,
        cache_ttl_s: float = DEFAULT_CACHE_TTL_S,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._app_data_dir = Path(app_data_dir) if app_data_dir is not None else None
        self._local_data_dir = Path(local_data_dir) if local_data_dir is not None else None
        self._busy_timeout_ms = max(100, int(busy_timeout_ms or DEFAULT_SQLITE_BUSY_TIMEOUT_MS))
        self._cache_ttl_s = max(0.0, _finite_float(cache_ttl_s, DEFAULT_CACHE_TTL_S))
        self._clock: Callable[[], float] = clock if callable(clock) else time.monotonic
        self._cache_lock = threading.RLock()
        self._snapshot_cache: dict[tuple[str, str], tuple[float, int, tuple[ResumeEntry, ...]]] = {}
        self._recorded: dict[tuple[str, str], dict[tuple[str, str], ResumeEntry]] = {}
        self._removed: dict[tuple[str, str], set[tuple[str, str]]] = {}

    def app_data_dir(self) -> Path:
        if self._app_data_dir is not None:
            return self._app_data_dir
        return _resolve_default_app_dir()

    def local_data_dir(self) -> Path:
        if self._local_data_dir is not None:
            return self._local_data_dir
        return _resolve_default_local_dir()

    def _scope_key(self) -> tuple[str, str]:
        return (str(self.app_data_dir()), str(self.local_data_dir()))

    def invalidate(self) -> None:
        """Invalidate the in-memory snapshot cache so the next ``list_recent()`` reloads from disk."""
        with self._cache_lock:
            self._snapshot_cache.clear()

    def clear_cache(self) -> None:
        """Alias for :meth:`invalidate`."""
        self.invalidate()

    def record(self, entry: ResumeEntry, *, explicit: bool = False) -> bool:
        """Record an in-memory resume entry (zero disk writes) and invalidate the snapshot cache."""
        if not isinstance(entry, ResumeEntry) or not entry.title or is_private_portal_entry(entry):
            return False
        target = entry
        if explicit:
            payload = _clone_json_value(entry.payload)
            payload["explicit"] = True
            target = ResumeEntry(
                workspace=entry.workspace,
                item_id=entry.item_id,
                title=entry.title,
                subtitle=entry.subtitle,
                progress_label=entry.progress_label,
                position_value=entry.position_value,
                updated_at=entry.updated_at,
                payload=payload,
            )
            if is_private_portal_entry(target):
                return False
        scope = self._scope_key()
        key = (target.workspace, target.item_id)
        with self._cache_lock:
            if len(self._recorded) >= self._MAX_SCOPES and scope not in self._recorded:
                self._recorded.clear()
                self._removed.clear()
            rec_map = self._recorded.setdefault(scope, {})
            rec_map[key] = target
            if len(rec_map) > self._MAX_RECORDED_PER_SCOPE:
                ranked = sorted(rec_map.items(), key=lambda kv: (-kv[1].updated_at, kv[0]))[: self._MAX_RECORDED_PER_SCOPE]
                self._recorded[scope] = dict(ranked)
            rem_set = self._removed.get(scope)
            if rem_set is not None:
                rem_set.discard(key)
            self._snapshot_cache.pop(scope, None)
        return True

    def remove(self, workspace_or_entry: str | ResumeEntry, item_id: str | None = None) -> bool:
        """Remove/hide a resume entry in memory (zero disk writes) and invalidate the snapshot cache."""
        if isinstance(workspace_or_entry, ResumeEntry):
            ws = workspace_or_entry.workspace.strip().lower()
            iid = workspace_or_entry.item_id.strip()
        else:
            ws = str(workspace_or_entry or "").strip().lower()
            iid = str(item_id or "").strip()
        if not ws or not iid:
            return False
        scope = self._scope_key()
        key = (ws, iid)
        with self._cache_lock:
            rec_map = self._recorded.get(scope)
            if rec_map is not None:
                rec_map.pop(key, None)
            self._removed.setdefault(scope, set()).add(key)
            self._snapshot_cache.pop(scope, None)
        return True

    def clear(self, workspace: str | None = None) -> None:
        """Clear in-memory recorded/removed state and invalidate the snapshot cache (zero disk writes)."""
        scope = self._scope_key()
        ws_filter = str(workspace or "").strip().lower()
        with self._cache_lock:
            if not ws_filter:
                self._recorded.pop(scope, None)
                self._removed.pop(scope, None)
            else:
                rec_map = self._recorded.get(scope)
                if rec_map is not None:
                    for k in [k for k in rec_map if k[0] == ws_filter]:
                        rec_map.pop(k, None)
                rem_set = self._removed.get(scope)
                if rem_set is not None:
                    for k in [k for k in rem_set if k[0] == ws_filter]:
                        rem_set.discard(k)
            self._snapshot_cache.pop(scope, None)

    def _read_cinema_candidates(
        self,
        *,
        limit: int = 3,
        errors: list[bool] | None = None,
    ) -> list[ResumeEntry]:
        cap = max(0, int(limit))
        if cap == 0:
            return []
        db_path = self.app_data_dir() / CINEMA_DB_FILENAME
        scan_limit = max(cap * 4, 16)

        def _read(conn: sqlite3.Connection) -> list[ResumeEntry]:
            cols = _table_columns(conn, "watch_history")
            if not cols or "title" not in cols:
                return []
            select_cols = [
                c
                for c in (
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
                    "position_s",
                    "duration_s",
                    "updated_at",
                )
                if c in cols
            ]
            order_col = "updated_at" if "updated_at" in cols else "rowid"
            sql = (
                f"SELECT {', '.join(select_cols)} FROM watch_history "
                f"WHERE LENGTH(TRIM(title)) > 0 ORDER BY {order_col} DESC LIMIT ?"
            )
            with contextlib.closing(conn.execute(sql, (scan_limit,))) as cur:
                rows = cur.fetchall()

            meaningful: list[ResumeEntry] = []
            accidental: list[ResumeEntry] = []
            for row in rows:
                r = dict(row)
                title = _clean_text(r.get("title"), max_len=120)
                if not title:
                    continue
                item_key = _clean_text(r.get("item_key"), max_len=160) or title
                source_id = _clean_text(r.get("source_id"), max_len=64)
                vod_id = _clean_text(r.get("vod_id"), max_len=64)
                detail_url = _clean_text(r.get("detail_url"), max_len=512)
                episode_url = _clean_text(r.get("episode_url"), max_len=512)
                poster_url = _clean_text(r.get("poster_url"), max_len=512)
                if _contains_private_portal_marker(item_key, title, source_id, detail_url, episode_url):
                    continue

                if "position_s" in r and r.get("position_s") is not None:
                    pos_s = max(0.0, _finite_float(r.get("position_s")))
                    pos_ms = max(0, int(round(pos_s * 1000.0)))
                else:
                    pos_ms = max(0, _safe_int(r.get("position_ms"), 0))
                    pos_s = round(pos_ms / 1000.0, 3)

                if "duration_s" in r and r.get("duration_s") is not None:
                    dur_s = max(0.0, _finite_float(r.get("duration_s")))
                    dur_ms = max(0, int(round(dur_s * 1000.0)))
                else:
                    dur_ms = max(0, _safe_int(r.get("duration_ms"), 0))
                    dur_s = round(dur_ms / 1000.0, 3)

                progress_pct = round(min(100.0, (pos_ms / dur_ms) * 100.0), 2) if dur_ms > 0 else 0.0
                ep_idx = max(0, _safe_int(r.get("episode_index"), 0))
                ep_name = _clean_text(r.get("episode_name"), max_len=64)
                route_name = _clean_text(r.get("route_name"), max_len=48)
                ep_label = ep_name or (f"第 {ep_idx + 1} 集" if (ep_idx > 0 or route_name) else "")
                subtitle = " · ".join(p for p in (ep_label, route_name) if p) or "在线影院"

                if dur_s > 0.0:
                    prog_lbl = f"{format_duration_seconds(pos_s)} / {format_duration_seconds(dur_s)}"
                elif pos_s > 0.0:
                    prog_lbl = f"已看 {format_duration_seconds(pos_s)}"
                else:
                    prog_lbl = ep_label or "刚开始"

                updated_at = max(0.0, _finite_float(r.get("updated_at"), 0.0))
                payload = {
                    "item_key": item_key,
                    "title": title,
                    "poster_url": poster_url,
                    "source_id": source_id,
                    "vod_id": vod_id,
                    "detail_url": detail_url,
                    "route_name": route_name,
                    "episode_index": ep_idx,
                    "episode_name": ep_name,
                    "episode_url": episode_url,
                    "position_ms": pos_ms,
                    "duration_ms": dur_ms,
                    "position_s": round(pos_s, 3),
                    "duration_s": round(dur_s, 3),
                    "progress_pct": progress_pct,
                    "target_page": "cinema_watch",
                }
                entry = ResumeEntry(
                    workspace="cinema",
                    item_id=item_key,
                    title=title,
                    subtitle=subtitle,
                    progress_label=prog_lbl,
                    position_value=round(pos_s, 3),
                    updated_at=updated_at,
                    payload=payload,
                )
                if not is_private_portal_entry(entry):
                    if is_accidental_video_click(entry):
                        if len(accidental) < cap:
                            accidental.append(entry)
                    else:
                        if len(meaningful) < cap:
                            meaningful.append(entry)
                    if len(meaningful) >= cap:
                        break
            return meaningful + accidental

        return _query_readonly_sqlite(db_path, _read, busy_timeout_ms=self._busy_timeout_ms, errors=errors)

    def list_cinema_recent(self, *, limit: int = 3) -> list[ResumeEntry]:
        cap = max(0, int(limit))
        if cap == 0:
            return []
        candidates = self._read_cinema_candidates(limit=cap)
        meaningful = [e for e in candidates if not is_accidental_video_click(e)]
        if meaningful:
            return meaningful[:cap]
        return candidates[:cap]

    def _read_ebook_recent(
        self,
        *,
        limit: int = 3,
        errors: list[bool] | None = None,
    ) -> list[ResumeEntry]:
        cap = max(0, int(limit))
        if cap == 0:
            return []
        db_path = self.app_data_dir() / EBOOK_DB_FILENAME

        def _read(conn: sqlite3.Connection) -> list[ResumeEntry]:
            b_cols = _table_columns(conn, "books")
            if not b_cols or "book_id" not in b_cols or "title" not in b_cols:
                return []
            rp_cols = _table_columns(conn, "reading_progress")
            bc_cols = _table_columns(conn, "book_chapters")

            has_rp = "book_id" in rp_cols
            has_bc = has_rp and {"book_id", "chapter_index", "title"}.issubset(bc_cols)

            authors_expr = "b.authors_json" if "authors_json" in b_cols else ("b.author" if "author" in b_cols else "''")
            provider_expr = "b.provider_id" if "provider_id" in b_cols else "''"
            src_url_expr = "b.source_url" if "source_url" in b_cols else "''"
            fmt_expr = "b.format" if "format" in b_cols else "''"
            tot_ch_expr = "b.total_chapters" if "total_chapters" in b_cols else "0"
            opened_expr = "b.last_opened_at" if "last_opened_at" in b_cols else "0.0"
            added_expr = "b.added_at" if "added_at" in b_cols else "0.0"

            if has_rp:
                ch_idx_expr = "COALESCE(rp.chapter_index, 0)" if "chapter_index" in rp_cols else "0"
                pg_idx_expr = "COALESCE(rp.page_index, 0)" if "page_index" in rp_cols else "0"
                tot_pg_expr = "COALESCE(rp.total_pages, 0)" if "total_pages" in rp_cols else "0"
                c_off_expr = "COALESCE(rp.char_offset, 0)" if "char_offset" in rp_cols else "0"
                s_rat_expr = "COALESCE(rp.scroll_ratio, 0.0)" if "scroll_ratio" in rp_cols else "0.0"
                pct_expr = "COALESCE(rp.progress_pct, 0.0)" if "progress_pct" in rp_cols else "0.0"
                rp_ts_expr = "COALESCE(rp.updated_at, 0.0)" if "updated_at" in rp_cols else "0.0"
                rp_ch_title = "rp.chapter_title" if "chapter_title" in rp_cols else "''"
                ch_title_expr = f"COALESCE(bc.title, {rp_ch_title}, '')" if has_bc else rp_ch_title
                bc_join = (
                    "LEFT JOIN book_chapters bc ON bc.book_id = b.book_id AND bc.chapter_index = COALESCE(rp.chapter_index, 0)"
                    if has_bc
                    else ""
                )
                sql = f"""
                    SELECT
                        b.book_id AS book_id,
                        b.title AS title,
                        {authors_expr} AS authors_raw,
                        {provider_expr} AS provider_id,
                        {src_url_expr} AS source_url,
                        {fmt_expr} AS fmt,
                        {tot_ch_expr} AS total_chapters,
                        {opened_expr} AS last_opened_at,
                        {added_expr} AS added_at,
                        CASE WHEN rp.book_id IS NOT NULL THEN 1 ELSE 0 END AS has_progress,
                        {ch_idx_expr} AS chapter_index,
                        {pg_idx_expr} AS page_index,
                        {tot_pg_expr} AS total_pages,
                        {c_off_expr} AS char_offset,
                        {s_rat_expr} AS scroll_ratio,
                        {pct_expr} AS progress_pct,
                        {rp_ts_expr} AS rp_updated_at,
                        {ch_title_expr} AS chapter_title,
                        MAX({rp_ts_expr}, {opened_expr}) AS recency_ts
                    FROM books b
                    LEFT JOIN reading_progress rp ON rp.book_id = b.book_id
                    {bc_join}
                    WHERE LENGTH(TRIM(b.title)) > 0
                      AND (rp.book_id IS NOT NULL OR {opened_expr} > 0)
                    ORDER BY recency_ts DESC, {added_expr} DESC
                    LIMIT ?
                """
            else:
                sql = f"""
                    SELECT
                        b.book_id AS book_id,
                        b.title AS title,
                        {authors_expr} AS authors_raw,
                        {provider_expr} AS provider_id,
                        {src_url_expr} AS source_url,
                        {fmt_expr} AS fmt,
                        {tot_ch_expr} AS total_chapters,
                        {opened_expr} AS last_opened_at,
                        {added_expr} AS added_at,
                        0 AS has_progress,
                        0 AS chapter_index,
                        0 AS page_index,
                        0 AS total_pages,
                        0 AS char_offset,
                        0.0 AS scroll_ratio,
                        0.0 AS progress_pct,
                        0.0 AS rp_updated_at,
                        '' AS chapter_title,
                        {opened_expr} AS recency_ts
                    FROM books b
                    WHERE LENGTH(TRIM(b.title)) > 0 AND {opened_expr} > 0
                    ORDER BY recency_ts DESC
                    LIMIT ?
                """

            with contextlib.closing(conn.execute(sql, (cap * 2,))) as cur:
                rows = cur.fetchall()

            out: list[ResumeEntry] = []
            for row in rows:
                r = dict(row)
                book_id = _clean_text(r.get("book_id"), max_len=120)
                title = _clean_text(r.get("title"), max_len=120)
                if not book_id or not title:
                    continue
                provider_id = _clean_text(r.get("provider_id"), max_len=64)
                source_url = _clean_text(r.get("source_url"), max_len=512)
                if _contains_private_portal_marker(book_id, title, provider_id, source_url):
                    continue

                author = _parse_authors_json(r.get("authors_raw"))
                ch_idx = max(0, _safe_int(r.get("chapter_index"), 0))
                tot_ch = max(0, _safe_int(r.get("total_chapters"), 0))
                ch_title = _clean_text(r.get("chapter_title"), max_len=72)
                if not ch_title and (tot_ch > 0 or ch_idx > 0 or bool(r.get("has_progress"))):
                    ch_title = f"第 {ch_idx + 1} 章"

                pct = max(0.0, min(100.0, _finite_float(r.get("progress_pct"), 0.0)))
                pct_lbl = _format_percent(pct)
                short_ch = ch_title if len(ch_title) <= 14 else f"{ch_title[:13]}…"
                prog_lbl = f"{short_ch} · {pct_lbl}" if short_ch else pct_lbl
                subtitle = " · ".join(p for p in (ch_title, author) if p) or "电子书阅读"

                updated_at = max(
                    0.0,
                    _finite_float(r.get("recency_ts"), 0.0) or _finite_float(r.get("added_at"), 0.0),
                )
                payload = {
                    "book_id": book_id,
                    "title": title,
                    "author": author,
                    "provider_id": provider_id,
                    "source_url": source_url,
                    "format": _clean_text(r.get("fmt"), max_len=24),
                    "chapter_index": ch_idx,
                    "chapter_title": ch_title,
                    "page_index": max(0, _safe_int(r.get("page_index"), 0)),
                    "total_pages": max(0, _safe_int(r.get("total_pages"), 0)),
                    "char_offset": max(0, _safe_int(r.get("char_offset"), 0)),
                    "scroll_ratio": max(0.0, min(1.0, _finite_float(r.get("scroll_ratio"), 0.0))),
                    "progress_pct": round(pct, 2),
                    "target_page": "ebook_reader",
                }
                entry = ResumeEntry(
                    workspace="ebook",
                    item_id=book_id,
                    title=title,
                    subtitle=subtitle,
                    progress_label=prog_lbl,
                    position_value=round(pct, 2),
                    updated_at=updated_at,
                    payload=payload,
                )
                if not is_private_portal_entry(entry):
                    out.append(entry)
                    if len(out) >= cap:
                        break
            return out

        return _query_readonly_sqlite(db_path, _read, busy_timeout_ms=self._busy_timeout_ms, errors=errors)

    def list_ebook_recent(self, *, limit: int = 3) -> list[ResumeEntry]:
        return self._read_ebook_recent(limit=limit)

    def _entry_from_music_session_dict(self, data: dict[str, Any], fallback_ts: float) -> ResumeEntry | None:
        raw_queue = data.get("queue")
        if not isinstance(raw_queue, list):
            raw_queue = data.get("tracks") if isinstance(data.get("tracks"), list) else data.get("items")
        queue = [item for item in raw_queue if isinstance(item, dict) and _clean_text(item.get("title"))] if isinstance(raw_queue, list) else []

        active_track: dict[str, Any] | None = None
        active_idx = 0
        queue_len = len(queue)
        if queue:
            raw_idx = data.get(
                "active_index",
                data.get("current_index", data.get("playlist_offset", data.get("index", 0))),
            )
            active_idx = max(0, min(_safe_int(raw_idx, 0), queue_len - 1))
            active_track = queue[active_idx]
        else:
            for key in ("current", "active_track", "track"):
                cand = data.get(key)
                if isinstance(cand, dict) and _clean_text(cand.get("title")):
                    active_track = cand
                    active_idx = max(0, _safe_int(data.get("active_index", data.get("playlist_offset", 0)), 0))
                    queue_len = max(active_idx + 1, _safe_int(data.get("queue_length", 1), 1))
                    break

        if active_track is None:
            return None

        title = _clean_text(active_track.get("title"), max_len=120)
        if not title:
            return None
        artist = _clean_text(active_track.get("artist"), max_len=80)
        album = _clean_text(active_track.get("album"), max_len=80)
        source = _clean_text(active_track.get("source"), max_len=32).lower()
        song_id = _clean_text(
            active_track.get("song_id") or active_track.get("track_id") or active_track.get("id"),
            max_len=120,
        )
        raw_url = _clean_text(active_track.get("url"), max_len=512)
        if _contains_private_portal_marker(title, artist, album, source, song_id, raw_url):
            return None

        pos_s = 0.0
        for sec_key in ("position_s", "position_sec"):
            if sec_key in data and data.get(sec_key) is not None:
                pos_s = max(0.0, _finite_float(data.get(sec_key)))
                break
            if sec_key in active_track and active_track.get(sec_key) is not None:
                pos_s = max(0.0, _finite_float(active_track.get(sec_key)))
                break
        else:
            if "position_ms" in data and data.get("position_ms") is not None:
                pos_s = round(max(0.0, _finite_float(data.get("position_ms"))) / 1000.0, 3)
            elif "position_ms" in active_track and active_track.get("position_ms") is not None:
                pos_s = round(max(0.0, _finite_float(active_track.get("position_ms"))) / 1000.0, 3)

        dur_s = max(0.0, _finite_float(active_track.get("duration_sec", active_track.get("duration_s", 0.0))))
        playlist_name = _clean_text(data.get("playlist_name"), max_len=64)
        offset_prefix = f"{playlist_name} {active_idx + 1}/{queue_len}" if playlist_name else f"队列 {active_idx + 1}/{queue_len}"
        prog_lbl = f"{offset_prefix} · {format_duration_seconds(pos_s)}" if pos_s > 0.0 else offset_prefix
        subtitle = " · ".join(p for p in (artist, album) if p) or (playlist_name or "音乐播放")

        ts = _finite_float(data.get("updated_at") or data.get("saved_at"), 0.0)
        if ts <= 0.0:
            ts = max(0.0, fallback_ts)

        item_id = song_id or (f"{source}:{title}" if source else f"queue:{active_idx}:{title}")
        pos_val = round(pos_s, 3) if pos_s > 0.0 else float(active_idx)
        payload = {
            "active_index": active_idx,
            "playlist_offset": active_idx,
            "queue_length": queue_len,
            "playlist_name": playlist_name,
            "play_mode": _clean_text(data.get("play_mode") or "loop", max_len=16),
            "source": source,
            "song_id": song_id,
            "title": title,
            "artist": artist,
            "album": album,
            "position_s": round(pos_s, 3),
            "duration_s": round(dur_s, 3),
            "origin": MUSIC_SESSION_FILENAME,
            "target_page": "music_player",
        }
        entry = ResumeEntry(
            workspace="music",
            item_id=item_id,
            title=title,
            subtitle=subtitle,
            progress_label=prog_lbl,
            position_value=pos_val,
            updated_at=ts,
            payload=payload,
        )
        return None if is_private_portal_entry(entry) else entry

    def _read_music_db_recent(
        self,
        *,
        limit: int = 3,
        errors: list[bool] | None = None,
    ) -> list[ResumeEntry]:
        db_path = self.app_data_dir() / MUSIC_DB_FILENAME

        def _read(conn: sqlite3.Connection) -> list[ResumeEntry]:
            results: list[ResumeEntry] = []

            # 1) Optional serialized session snapshot in music_prefs
            pref_cols = _table_columns(conn, "music_prefs")
            if {"key", "value"}.issubset(pref_cols):
                ts_col = "updated_at" if "updated_at" in pref_cols else "0.0"
                with contextlib.closing(
                    conn.execute(
                        f"SELECT key, value, {ts_col} AS ts FROM music_prefs "
                        "WHERE key IN ('last_session', 'last_session_json', 'resume_state') "
                        "ORDER BY ts DESC LIMIT 1"
                    )
                ) as cur:
                    prow = cur.fetchone()
                if prow is not None:
                    try:
                        pdata = json.loads(str(prow["value"] or ""))
                        if isinstance(pdata, dict):
                            pe = self._entry_from_music_session_dict(pdata, _finite_float(prow["ts"], 0.0))
                            if pe is not None:
                                results.append(pe)
                    except (ValueError, TypeError):
                        pass

            # 2) User playlist tracks with playlist offset
            upt_cols = _table_columns(conn, "user_playlist_tracks")
            up_cols = _table_columns(conn, "user_playlists")
            if len(results) < limit and {"playlist_id", "position", "track_id", "payload_json"}.issubset(upt_cols):
                added_col = "upt.added_at" if "added_at" in upt_cols else "0.0"
                join_up = (
                    "LEFT JOIN user_playlists up ON up.id = upt.playlist_id"
                    if {"id", "name"}.issubset(up_cols)
                    else ""
                )
                pl_name_expr = "COALESCE(up.name, '我的歌单')" if join_up else "'我的歌单'"
                pl_ts_expr = (
                    f"MAX({added_col}, COALESCE(up.updated_at, 0.0))"
                    if (join_up and "updated_at" in up_cols)
                    else added_col
                )
                with contextlib.closing(
                    conn.execute(
                        f"""
                        SELECT
                            upt.playlist_id AS playlist_id,
                            upt.position AS position,
                            upt.track_id AS track_id,
                            upt.payload_json AS payload_json,
                            {pl_name_expr} AS playlist_name,
                            {pl_ts_expr} AS recency_ts,
                            (SELECT COUNT(*) FROM user_playlist_tracks c WHERE c.playlist_id = upt.playlist_id) AS pl_total
                        FROM user_playlist_tracks upt
                        {join_up}
                        ORDER BY recency_ts DESC, upt.position ASC
                        LIMIT ?
                        """,
                        (limit,),
                    )
                ) as cur:
                    pl_rows = cur.fetchall()
                for row in pl_rows:
                    try:
                        meta = json.loads(str(row["payload_json"] or "{}"))
                    except (ValueError, TypeError):
                        meta = {}
                    if not isinstance(meta, dict):
                        continue
                    title = _clean_text(meta.get("title"), max_len=120)
                    if not title:
                        continue
                    artist = _clean_text(meta.get("artist"), max_len=80)
                    album = _clean_text(meta.get("album"), max_len=80)
                    pl_name = _clean_text(row["playlist_name"], max_len=48) or "我的歌单"
                    pos_idx = max(0, _safe_int(row["position"], 0))
                    pl_total = max(pos_idx + 1, _safe_int(row["pl_total"], 1))
                    tid = _clean_text(row["track_id"], max_len=120) or f"pl:{pos_idx}:{title}"
                    entry = ResumeEntry(
                        workspace="music",
                        item_id=tid,
                        title=title,
                        subtitle=" · ".join(p for p in (artist, pl_name) if p) or pl_name,
                        progress_label=f"歌单 {pos_idx + 1}/{pl_total}",
                        position_value=float(pos_idx),
                        updated_at=max(0.0, _finite_float(row["recency_ts"], 0.0)),
                        payload={
                            "playlist_id": _clean_text(row["playlist_id"], max_len=64),
                            "playlist_name": pl_name,
                            "playlist_offset": pos_idx,
                            "queue_length": pl_total,
                            "track_id": tid,
                            "title": title,
                            "artist": artist,
                            "album": album,
                            "origin": MUSIC_DB_FILENAME,
                            "target_page": "music_library",
                        },
                    )
                    if not is_private_portal_entry(entry):
                        results.append(entry)
                        if len(results) >= limit:
                            return results

            # 3) Local lossless tracks fallback
            tr_cols = _table_columns(conn, "music_tracks")
            if len(results) < limit and {"id", "title"}.issubset(tr_cols):
                artist_expr = "artist" if "artist" in tr_cols else "''"
                album_expr = "album" if "album" in tr_cols else "''"
                dur_expr = "duration_sec" if "duration_sec" in tr_cols else "0.0"
                added_expr = "added_at" if "added_at" in tr_cols else "0.0"
                with contextlib.closing(
                    conn.execute(
                        f"""
                        SELECT id, title, {artist_expr} AS artist, {album_expr} AS album,
                               {dur_expr} AS duration_sec, {added_expr} AS added_at
                        FROM music_tracks
                        WHERE LENGTH(TRIM(title)) > 0
                        ORDER BY {added_expr} DESC
                        LIMIT ?
                        """,
                        (limit,),
                    )
                ) as cur:
                    trows = cur.fetchall()
                for row in trows:
                    title = _clean_text(row["title"], max_len=120)
                    tid = _clean_text(row["id"], max_len=120)
                    if not title or not tid:
                        continue
                    artist = _clean_text(row["artist"], max_len=80)
                    album = _clean_text(row["album"], max_len=80)
                    dur_s = max(0.0, _finite_float(row["duration_sec"], 0.0))
                    entry = ResumeEntry(
                        workspace="music",
                        item_id=tid,
                        title=title,
                        subtitle=" · ".join(p for p in (artist, album) if p) or "本地曲库",
                        progress_label=format_duration_seconds(dur_s) if dur_s > 0.0 else "本地无损",
                        position_value=0.0,
                        updated_at=max(0.0, _finite_float(row["added_at"], 0.0)),
                        payload={
                            "track_id": tid,
                            "title": title,
                            "artist": artist,
                            "album": album,
                            "duration_s": round(dur_s, 3),
                            "origin": MUSIC_DB_FILENAME,
                            "target_page": "music_library",
                        },
                    )
                    if not is_private_portal_entry(entry):
                        results.append(entry)
                        if len(results) >= limit:
                            break
            return results

        return _query_readonly_sqlite(db_path, _read, busy_timeout_ms=self._busy_timeout_ms, errors=errors)

    def _read_music_recent(
        self,
        *,
        limit: int = 3,
        errors: list[bool] | None = None,
    ) -> list[ResumeEntry]:
        cap = max(0, int(limit))
        if cap == 0:
            return []
        collected: list[ResumeEntry] = []
        seen_keys: set[str] = set()

        session_path = self.app_data_dir() / MUSIC_SESSION_FILENAME
        sdata, smtime = _read_bounded_json_dict(session_path, errors=errors)
        if sdata is not None:
            se = self._entry_from_music_session_dict(sdata, smtime)
            if se is not None:
                collected.append(se)
                seen_keys.add(f"{se.title.lower()}|{se.item_id.lower()}")

        if len(collected) < cap:
            for dbe in self._read_music_db_recent(limit=cap, errors=errors):
                dedup_k = f"{dbe.title.lower()}|{dbe.item_id.lower()}"
                if dedup_k in seen_keys:
                    continue
                seen_keys.add(dedup_k)
                collected.append(dbe)
                if len(collected) >= cap:
                    break

        collected.sort(key=lambda e: (-e.updated_at, e.item_id))
        return collected[:cap]

    def list_music_recent(self, *, limit: int = 3) -> list[ResumeEntry]:
        return self._read_music_recent(limit=limit)

    def _resolve_live_prefs_path(self) -> Path:
        app_cand = self.app_data_dir() / LIVE_PREFS_FILENAME
        if self._app_data_dir is not None and app_cand.is_file():
            return app_cand
        loc_cand = self.local_data_dir() / LIVE_PREFS_FILENAME
        if loc_cand.is_file():
            return loc_cand
        return app_cand

    def _read_live_recent(
        self,
        *,
        limit: int = 2,
        errors: list[bool] | None = None,
    ) -> list[ResumeEntry]:
        cap = max(0, int(limit))
        if cap == 0:
            return []
        prefs_path = self._resolve_live_prefs_path()
        prefs, pmtime = _read_bounded_json_dict(prefs_path, errors=errors)
        if prefs is None:
            return []

        raw_lwc = prefs.get("last_watched_channel")
        top_last_key = _clean_str_field(prefs.get("last_channel_key"), max_len=160)
        lwc_dict: dict[str, Any] | None = raw_lwc if isinstance(raw_lwc, dict) else None
        legacy_lwc_str = _clean_str_field(raw_lwc, max_len=160) if isinstance(raw_lwc, str) else ""

        # Strictly read-only in-memory filter for retired non-YouTube official_web snapshots.
        if lwc_dict is not None:
            raw_dict_url = _clean_str_field(lwc_dict.get("url") or lwc_dict.get("stream_url"), max_len=2048)
            raw_dict_st = _clean_str_field(lwc_dict.get("source_type"), max_len=24)
            _norm_st, is_retired = _normalize_live_source_type(raw_dict_st, _clean_live_url(raw_dict_url))
            if is_retired:
                retired_key = _clean_str_field(
                    lwc_dict.get("key")
                    or lwc_dict.get("channel_key")
                    or lwc_dict.get("channel_id")
                    or lwc_dict.get("id")
                    or lwc_dict.get("active_line_key"),
                    max_len=160,
                )
                lwc_dict = None
                if not top_last_key or top_last_key == retired_key:
                    return []

        lwc_key = ""
        lwc_active_key = ""
        lwc_name = ""
        raw_lwc_url = ""
        if lwc_dict is not None:
            lwc_key = _clean_str_field(
                lwc_dict.get("key")
                or lwc_dict.get("channel_key")
                or lwc_dict.get("channel_id")
                or lwc_dict.get("id")
                or lwc_dict.get("active_line_key"),
                max_len=160,
            )
            lwc_active_key = _clean_str_field(lwc_dict.get("active_line_key"), max_len=160)
            lwc_name = _clean_str_field(
                lwc_dict.get("name") or lwc_dict.get("channel_name"),
                max_len=120,
            )
            raw_lwc_url = _clean_str_field(
                lwc_dict.get("url") or lwc_dict.get("stream_url"),
                max_len=2048,
            )

        ch_key = lwc_key or legacy_lwc_str or top_last_key
        if not ch_key and lwc_dict is not None and lwc_name and _clean_live_url(raw_lwc_url):
            ch_key = lwc_name
        if not ch_key:
            return []

        active_line_key = lwc_active_key or ch_key
        allow_top_channel_fallback = (
            lwc_dict is None
            or not top_last_key
            or top_last_key in (ch_key, active_line_key)
        )

        # Secondary metadata lookup from persisted recent_channels (matching key) and builtin catalog.
        recent_match: dict[str, Any] = {}
        raw_recent = prefs.get("recent_channels")
        if isinstance(raw_recent, list):
            for item in raw_recent:
                if not isinstance(item, dict):
                    continue
                rk = _clean_str_field(
                    item.get("key") or item.get("channel_key") or item.get("channel_id") or item.get("id"),
                    max_len=160,
                )
                if rk and rk in (ch_key, active_line_key):
                    recent_match = item
                    break

        specs = _builtin_live_channel_specs()
        cat_spec = specs.get(active_line_key) or specs.get(ch_key) or {}

        raw_top_name = _clean_str_field(prefs.get("last_channel_name"), max_len=120) if allow_top_channel_fallback else ""
        raw_top_country = (
            _clean_str_field(prefs.get("last_channel_country"), max_len=48) if allow_top_channel_fallback else ""
        )
        raw_top_category = (
            _clean_str_field(prefs.get("last_channel_category"), max_len=48) if allow_top_channel_fallback else ""
        )
        raw_top_url = _clean_str_field(prefs.get("last_channel_url"), max_len=2048) if allow_top_channel_fallback else ""
        raw_top_src = _clean_str_field(prefs.get("last_source_key"), max_len=64)

        raw_lwc_src_key = _clean_str_field(lwc_dict.get("source_key"), max_len=64) if lwc_dict else ""
        raw_lwc_src_id = _clean_str_field(lwc_dict.get("source_id"), max_len=64) if lwc_dict else ""
        raw_lwc_provider = _clean_str_field(lwc_dict.get("provider"), max_len=80) if lwc_dict else ""
        raw_lwc_country = _clean_str_field(lwc_dict.get("country"), max_len=48) if lwc_dict else ""
        raw_lwc_language = _clean_str_field(lwc_dict.get("language"), max_len=48) if lwc_dict else ""
        raw_lwc_category = _clean_str_field(lwc_dict.get("category"), max_len=48) if lwc_dict else ""
        raw_lwc_group = _clean_str_field(lwc_dict.get("group"), max_len=120) if lwc_dict else ""
        raw_lwc_logo = _clean_str_field(lwc_dict.get("logo"), max_len=1024) if lwc_dict else ""
        raw_lwc_tvg_id = _clean_str_field(lwc_dict.get("tvg_id"), max_len=120) if lwc_dict else ""
        raw_lwc_referrer = _clean_str_field(lwc_dict.get("referrer"), max_len=1024) if lwc_dict else ""
        raw_lwc_ua = _clean_str_field(lwc_dict.get("user_agent"), max_len=256) if lwc_dict else ""

        recent_name = _clean_str_field(recent_match.get("name") or recent_match.get("channel_name"), max_len=120)
        recent_provider = _clean_str_field(recent_match.get("provider"), max_len=80)
        recent_country = _clean_str_field(recent_match.get("country"), max_len=48)
        recent_language = _clean_str_field(recent_match.get("language"), max_len=48)
        recent_category = _clean_str_field(recent_match.get("category"), max_len=48)
        recent_group = _clean_str_field(recent_match.get("group"), max_len=120)
        recent_tvg_id = _clean_str_field(recent_match.get("tvg_id"), max_len=120)
        recent_url = _clean_str_field(recent_match.get("url") or recent_match.get("stream_url"), max_len=2048)
        recent_logo = _clean_str_field(recent_match.get("logo"), max_len=1024)
        recent_st = _clean_str_field(recent_match.get("source_type"), max_len=24)

        if _contains_private_portal_marker(
            ch_key,
            active_line_key,
            lwc_name,
            raw_top_name,
            raw_top_src,
            raw_top_url,
            raw_lwc_src_key,
            raw_lwc_src_id,
            raw_lwc_provider,
            raw_lwc_group,
            raw_lwc_url,
            raw_lwc_logo,
            raw_lwc_tvg_id,
            raw_lwc_referrer,
            recent_name,
            recent_provider,
            recent_group,
            recent_url,
            recent_logo,
            recent_tvg_id,
        ):
            return []

        ch_name = lwc_name or recent_name or str(cat_spec.get("name") or "") or raw_top_name or ch_key
        provider = raw_lwc_provider or recent_provider or str(cat_spec.get("provider") or "")
        country = raw_lwc_country or recent_country or str(cat_spec.get("country") or "") or raw_top_country
        language = raw_lwc_language or recent_language or str(cat_spec.get("language") or "")
        category = raw_lwc_category or recent_category or str(cat_spec.get("category") or "") or raw_top_category
        group = raw_lwc_group or recent_group or str(cat_spec.get("group") or "")
        tvg_id = raw_lwc_tvg_id or recent_tvg_id or str(cat_spec.get("tvg_id") or "")

        source_key = raw_lwc_src_key or raw_top_src or raw_lwc_src_id
        source_id = raw_lwc_src_id or raw_lwc_src_key or raw_top_src

        stream_url = (
            _clean_live_url(raw_lwc_url)
            or _clean_live_url(recent_url)
            or str(cat_spec.get("url") or "")
            or _clean_live_url(raw_top_url)
        )
        logo = (
            _clean_live_url(raw_lwc_logo, max_len=1024)
            or _clean_live_url(recent_logo, max_len=1024)
            or str(cat_spec.get("logo") or "")
        )
        referrer = _clean_live_url(raw_lwc_referrer, max_len=1024) or str(cat_spec.get("referrer") or "")
        user_agent = raw_lwc_ua or str(cat_spec.get("user_agent") or "")

        backup_urls, had_private_backup = _extract_backup_urls(
            lwc_dict.get("backup_urls") if lwc_dict else None,
            lwc_dict.get("lines") if lwc_dict else None,
            recent_match.get("backup_urls"),
            recent_match.get("lines"),
            cat_spec.get("backup_urls"),
            primary_url=stream_url,
        )
        if had_private_backup:
            return []

        raw_st = (
            _clean_str_field(lwc_dict.get("source_type"), max_len=24) if lwc_dict else ""
        ) or recent_st or str(cat_spec.get("source_type") or "")
        source_type, st_retired = _normalize_live_source_type(raw_st, stream_url)
        if st_retired:
            return []

        subtitle = " · ".join(p for p in (country, category) if p) or (provider or group or "直播频道")
        ts = _positive_finite_float(
            lwc_dict.get("watched_at") if lwc_dict else None,
            lwc_dict.get("updated_at") if lwc_dict else None,
            lwc_dict.get("timestamp") if lwc_dict else None,
            lwc_dict.get("last_played_at") if lwc_dict else None,
            prefs.get("updated_at"),
            prefs.get("last_played_at"),
            prefs.get("watched_at"),
            prefs.get("timestamp"),
        )
        if ts <= 0.0:
            ts = max(0.0, pmtime)

        channel_snapshot: dict[str, Any] = {
            "key": ch_key,
            "active_line_key": active_line_key,
            "name": ch_name,
            "provider": provider,
            "country": country,
            "language": language,
            "category": category,
            "url": stream_url,
            "backup_urls": list(backup_urls),
            "source_type": source_type,
            "logo": logo,
            "group": group,
            "tvg_id": tvg_id,
            "source_key": source_key,
            "source_id": source_id,
            "watched_at": ts,
        }
        if referrer:
            channel_snapshot["referrer"] = referrer
        if user_agent:
            channel_snapshot["user_agent"] = user_agent

        payload: dict[str, Any] = {
            "channel_key": ch_key,
            "channel_id": ch_key,
            "active_line_key": active_line_key,
            "channel_name": ch_name,
            "name": ch_name,
            "url": stream_url,
            "stream_url": stream_url,
            "backup_urls": list(backup_urls),
            "source_type": source_type,
            "source_key": source_key,
            "source_id": source_id,
            "provider": provider,
            "country": country,
            "language": language,
            "category": category,
            "group": group,
            "logo": logo,
            "tvg_id": tvg_id,
            "watched_at": ts,
            "timestamp": ts,
            "target_page": "live_home",
            "last_watched_channel": channel_snapshot,
        }

        entry = ResumeEntry(
            workspace="live",
            item_id=ch_key,
            title=ch_name,
            subtitle=subtitle,
            progress_label="上次频道",
            position_value=0.0,
            updated_at=ts,
            payload=payload,
        )
        return [] if is_private_portal_entry(entry) else [entry]

    def list_live_recent(self, *, limit: int = 2) -> list[ResumeEntry]:
        return self._read_live_recent(limit=limit)

    def _build_snapshot(self, *, per_workspace_limit: int) -> tuple[tuple[ResumeEntry, ...], bool]:
        errors: list[bool] = []
        scope = self._scope_key()
        with self._cache_lock:
            recorded_copy = dict(self._recorded.get(scope, ()))
            removed_copy = set(self._removed.get(scope, ()))

        by_key: dict[tuple[str, str], ResumeEntry] = {}
        for batch in (
            self._read_cinema_candidates(limit=per_workspace_limit, errors=errors),
            self._read_ebook_recent(limit=per_workspace_limit, errors=errors),
            self._read_music_recent(limit=per_workspace_limit, errors=errors),
            self._read_live_recent(limit=min(2, per_workspace_limit), errors=errors),
        ):
            for entry in batch:
                if entry.workspace in PUBLIC_RESUME_WORKSPACES and entry.title and not is_private_portal_entry(entry):
                    key = (entry.workspace, entry.item_id)
                    if key in removed_copy:
                        continue
                    prev = by_key.get(key)
                    if prev is None or entry.updated_at >= prev.updated_at:
                        by_key[key] = entry

        for key, entry in recorded_copy.items():
            if key in removed_copy:
                continue
            if entry.workspace in PUBLIC_RESUME_WORKSPACES and entry.title and not is_private_portal_entry(entry):
                by_key[key] = entry

        merged = list(by_key.values())
        merged.sort(
            key=lambda e: (
                -e.updated_at,
                _WORKSPACE_TIE_RANK.get(e.workspace, 99),
                e.item_id,
            )
        )
        return tuple(merged), bool(errors)

    def list_recent(
        self,
        *,
        limit: int = 3,
        per_workspace_limit: int = 3,
        use_cache: bool = True,
    ) -> list[ResumeEntry]:
        """Aggregate and rank recent resume entries across public Studio workspaces."""
        cap = max(0, int(limit))
        if cap == 0:
            return []
        ws_cap = max(1, min(12, int(per_workspace_limit)))
        scope = self._scope_key()
        ttl = self._cache_ttl_s
        if use_cache and ttl > 0.0:
            now = self._clock()
            with self._cache_lock:
                cached = self._snapshot_cache.get(scope)
                if cached is not None:
                    cached_at, cached_ws_cap, raw_entries = cached
                    if cached_ws_cap >= ws_cap and (now - cached_at) < ttl:
                        return _select_top_resume_entries(raw_entries, limit=cap, per_workspace_limit=ws_cap)

        fetch_cap = max(ws_cap, self._DEFAULT_CACHE_PER_WS_LIMIT) if (use_cache and ttl > 0.0) else ws_cap
        raw_entries, had_errors = self._build_snapshot(per_workspace_limit=fetch_cap)
        if use_cache and ttl > 0.0 and not had_errors:
            with self._cache_lock:
                if len(self._snapshot_cache) >= self._MAX_SCOPES and scope not in self._snapshot_cache:
                    self._snapshot_cache.clear()
                self._snapshot_cache[scope] = (self._clock(), fetch_cap, raw_entries)
        return _select_top_resume_entries(raw_entries, limit=cap, per_workspace_limit=ws_cap)

    def latest(self) -> ResumeEntry | None:
        rows = self.list_recent(limit=1, per_workspace_limit=1)
        return rows[0] if rows else None


_SHARED_HUB = GlobalResumeHub()


def shared_global_resume_hub() -> GlobalResumeHub:
    """Return the process-wide read-only ``GlobalResumeHub`` resolving ``app_dir()`` dynamically."""
    return _SHARED_HUB


__all__ = [
    "ACCIDENTAL_VIDEO_MIN_POSITION_MS",
    "ACCIDENTAL_VIDEO_MIN_PROGRESS_PCT",
    "CINEMA_DB_FILENAME",
    "DEFAULT_CACHE_TTL_S",
    "DEFAULT_SQLITE_BUSY_TIMEOUT_MS",
    "EBOOK_DB_FILENAME",
    "GlobalResumeHub",
    "LIVE_PREFS_FILENAME",
    "MUSIC_DB_FILENAME",
    "MUSIC_SESSION_FILENAME",
    "PUBLIC_RESUME_WORKSPACES",
    "ResumeEntry",
    "format_duration_seconds",
    "is_accidental_video_click",
    "is_private_portal_entry",
    "shared_global_resume_hub",
]
