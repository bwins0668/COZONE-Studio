"""Scoped persistent & RAM-only search history store for COZONE workspaces."""
from __future__ import annotations

import json
from pathlib import Path
import re
import threading
import time
from typing import Iterable

from . import durable as _durable
from . import settings as _settings

SCHEMA_VERSION = 1
MAX_QUERY_LEN = 80
DEFAULT_MAX_ITEMS = 12
HISTORY_FILENAME = "search_history.json"

PUBLIC_SCOPES: tuple[str, ...] = (
    "cinema",
    "live",
    "music",
    "cnhifi",
    "ebook",
    "discover",
    "library",
    "omnibar",
)

SCOPE_LABELS: dict[str, str] = {
    "cinema": "影院",
    "live": "直播",
    "music": "音乐",
    "cnhifi": "CNHiFi",
    "ebook": "电子书",
    "discover": "全网搜源",
    "library": "作品库",
    "omnibar": "顶栏搜源",
}

_URL_PREFIXES: tuple[str, ...] = (
    "http://",
    "https://",
    "magnet:",
    "ed2k://",
    "ftp://",
    "rtmp://",
    "rtsp://",
    "mms://",
    "file://",
)

_SENSITIVE_FRAGMENTS: tuple[str, ...] = (
    "token=",
    "access_token=",
    "refresh_token=",
    "cookie=",
    "cookies=",
    "sessdata=",
    "password=",
    "passwd=",
    "pwd=",
    "secret=",
    "api_key=",
    "apikey=",
)

_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
_USERINFO_URL_RE = re.compile(r"://[^\s/@]+:[^\s/@]*@")
_WS_RE = re.compile(r"\s+")


def sanitize_search_query(raw: str, *, max_len: int = MAX_QUERY_LEN) -> str:
    """Normalize whitespace and clamp length of a search query."""
    cleaned = _WS_RE.sub(" ", str(raw or "")).strip()
    if max_len > 0 and len(cleaned) > max_len:
        cleaned = cleaned[:max_len].strip()
    return cleaned


def should_record_query(raw: str) -> bool:
    """Return True when ``raw`` is a safe user search keyword (not a URL, local path, or credential)."""
    q = sanitize_search_query(raw)
    if not q:
        return False
    low = q.lower()
    if low.startswith(_URL_PREFIXES):
        return False
    if "://" in low and (
        any(p in low for p in _URL_PREFIXES) or _USERINFO_URL_RE.search(q) is not None
    ):
        return False
    if any(frag in low for frag in _SENSITIVE_FRAGMENTS):
        return False
    if _WIN_DRIVE_RE.match(q) or q.startswith("\\\\"):
        return False
    return True


def default_search_history_path(base_dir: Path | str | None = None) -> Path:
    """Resolve ``search_history.json`` dynamically under ``base_dir`` or ``settings.app_dir()``."""
    root = Path(base_dir) if base_dir is not None else Path(_settings.app_dir())
    return root / HISTORY_FILENAME


def _normalize_scope(scope: str) -> str:
    return str(scope or "").strip().lower()


def _filter_by_prefix(queries: Iterable[str], prefix: str, limit: int) -> list[str]:
    lim = max(1, int(limit or 1))
    needle = sanitize_search_query(prefix).casefold()
    if not needle:
        return list(queries)[:lim]
    starts: list[str] = []
    contains: list[str] = []
    for q in queries:
        folded = q.casefold()
        if folded.startswith(needle):
            starts.append(q)
        elif needle in folded:
            contains.append(q)
    return (starts + contains)[:lim]


class SearchHistoryStore:
    """Thread-safe, durable, scoped MRU search history store."""

    def __init__(
        self,
        base_dir: Path | str | None = None,
        *,
        max_items: int = DEFAULT_MAX_ITEMS,
    ) -> None:
        self._base_dir = Path(base_dir) if base_dir is not None else None
        self._max_items = max(1, int(max_items or DEFAULT_MAX_ITEMS))
        self._lock = threading.RLock()
        self._cached_path: Path | None = None
        self._cached_mtime_ns: int = -1
        self._scopes: dict[str, list[dict[str, object]]] = {}

    @property
    def path(self) -> Path:
        return default_search_history_path(self._base_dir)

    def _parse_scopes_payload(self, data: object) -> dict[str, list[dict[str, object]]]:
        if not isinstance(data, dict):
            return {}
        raw_scopes = data.get("scopes")
        if not isinstance(raw_scopes, dict):
            return {}
        parsed: dict[str, list[dict[str, object]]] = {}
        for raw_scope, raw_entries in raw_scopes.items():
            sc = _normalize_scope(str(raw_scope))
            if not sc or not isinstance(raw_entries, list):
                continue
            cleaned_list: list[dict[str, object]] = []
            seen: set[str] = set()
            for item in raw_entries:
                if isinstance(item, dict):
                    raw_q = str(item.get("q") or "")
                    try:
                        ts = float(item.get("ts") or 0.0)
                    except (TypeError, ValueError):
                        ts = 0.0
                else:
                    raw_q = str(item or "")
                    ts = 0.0
                q = sanitize_search_query(raw_q)
                if not q or not should_record_query(q):
                    continue
                cf = q.casefold()
                if cf in seen:
                    continue
                seen.add(cf)
                cleaned_list.append({"q": q, "ts": ts})
                if len(cleaned_list) >= self._max_items:
                    break
            if cleaned_list:
                parsed[sc] = cleaned_list
        return parsed

    def _ensure_loaded_locked(self) -> dict[str, list[dict[str, object]]]:
        p = self.path
        try:
            st = p.stat()
            mtime_ns = int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)))
        except OSError:
            mtime_ns = -1

        if self._cached_path == p and self._cached_mtime_ns == mtime_ns:
            return self._scopes

        self._cached_path = p
        self._cached_mtime_ns = mtime_ns
        if mtime_ns < 0:
            self._scopes = {}
            return self._scopes

        res = _durable.read_json(p, expect=dict)
        self._scopes = self._parse_scopes_payload(res.data)
        return self._scopes

    def _save_locked(self) -> None:
        p = self.path
        payload = {
            "schema": SCHEMA_VERSION,
            "scopes": {
                sc: [{"q": str(e["q"]), "ts": float(e["ts"])} for e in entries[: self._max_items]]
                for sc, entries in self._scopes.items()
                if entries
            },
        }
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        p.parent.mkdir(parents=True, exist_ok=True)
        _durable.atomic_write_text(p, text)
        self._cached_path = p
        try:
            st = p.stat()
            self._cached_mtime_ns = int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)))
        except OSError:
            self._cached_mtime_ns = -1

    def record(self, scope: str, query: str) -> list[str]:
        """Record a search query in ``scope`` (deduped case-insensitively, MRU first)."""
        sc = _normalize_scope(scope)
        if not sc:
            return []
        clean = sanitize_search_query(query)
        with self._lock:
            scopes = self._ensure_loaded_locked()
            existing = list(scopes.get(sc, ()))
            if not clean or not should_record_query(clean):
                return [str(e["q"]) for e in existing]
            prev_max = max((float(e.get("ts") or 0.0) for e in existing), default=0.0)
            for other_entries in scopes.values():
                for e in other_entries:
                    ts_val = float(e.get("ts") or 0.0)
                    if ts_val > prev_max:
                        prev_max = ts_val
            now = max(time.time(), prev_max + 1e-4)
            cf = clean.casefold()
            filtered = [e for e in existing if str(e.get("q") or "").casefold() != cf]
            updated = [{"q": clean, "ts": now}] + filtered[: self._max_items - 1]
            scopes[sc] = updated
            self._save_locked()
            return [str(e["q"]) for e in updated]

    def list_recent(self, scope: str, *, prefix: str = "", limit: int = 8) -> list[str]:
        """Return recent queries for ``scope``, optionally filtered by ``prefix``."""
        sc = _normalize_scope(scope)
        if not sc:
            return []
        with self._lock:
            scopes = self._ensure_loaded_locked()
            entries = scopes.get(sc, ())
            queries = [str(e["q"]) for e in entries]
        return _filter_by_prefix(queries, prefix, limit)

    def list_global_recent(
        self,
        *,
        prefix: str = "",
        limit: int = 8,
        scopes: tuple[str, ...] | None = None,
    ) -> list[tuple[str, str]]:
        """Aggregate recent ``(scope, query)`` pairs across public scopes sorted by recency."""
        lim = max(1, int(limit or 1))
        allowed = tuple(_normalize_scope(s) for s in (scopes if scopes is not None else PUBLIC_SCOPES))
        needle = sanitize_search_query(prefix).casefold()
        with self._lock:
            data = self._ensure_loaded_locked()
            rows: list[tuple[float, str, str]] = []
            for sc in allowed:
                for e in data.get(sc, ()):
                    q = str(e.get("q") or "")
                    ts = float(e.get("ts") or 0.0)
                    if not q:
                        continue
                    if needle and needle not in q.casefold():
                        continue
                    rows.append((ts, sc, q))

        # Rank prefix matches ahead of mid-string matches when prefix is provided, then by recency
        if needle:
            rows.sort(key=lambda r: (0 if r[2].casefold().startswith(needle) else 1, -r[0]))
        else:
            rows.sort(key=lambda r: -r[0])

        out: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for _ts, sc, q in rows:
            key = (sc, q.casefold())
            if key in seen:
                continue
            seen.add(key)
            out.append((sc, q))
            if len(out) >= lim:
                break
        return out

    def remove(self, scope: str, query: str) -> list[str]:
        """Remove a single query from ``scope`` (case-insensitive match)."""
        sc = _normalize_scope(scope)
        if not sc:
            return []
        target = sanitize_search_query(query).casefold()
        with self._lock:
            scopes = self._ensure_loaded_locked()
            existing = list(scopes.get(sc, ()))
            if not target or not existing:
                return [str(e["q"]) for e in existing]
            remaining = [e for e in existing if str(e.get("q") or "").casefold() != target]
            if len(remaining) != len(existing):
                if remaining:
                    scopes[sc] = remaining
                else:
                    scopes.pop(sc, None)
                self._save_locked()
            return [str(e["q"]) for e in remaining]

    def clear(self, scope: str | None = None) -> int:
        """Clear one scope (or all scopes when ``scope is None``) and return count removed.

        Rolls back in-memory state if atomic persistence fails so memory and disk never diverge.
        """
        with self._lock:
            scopes = self._ensure_loaded_locked()
            snapshot = {k: [dict(e) for e in v] for k, v in scopes.items()}
            prev_mtime = self._cached_mtime_ns
            try:
                if scope is not None:
                    sc = _normalize_scope(scope)
                    existing = scopes.pop(sc, [])
                    removed = len(existing)
                    if removed:
                        self._save_locked()
                    return removed
                removed = sum(len(entries) for entries in scopes.values())
                if removed or self.path.is_file():
                    scopes.clear()
                    self._save_locked()
                return removed
            except Exception:
                self._scopes = snapshot
                self._cached_mtime_ns = prev_mtime
                raise

    def total_count(self) -> int:
        """Return total number of recorded queries across all scopes."""
        with self._lock:
            scopes = self._ensure_loaded_locked()
            return sum(len(entries) for entries in scopes.values())


class EphemeralSearchHistory:
    """Strictly RAM-only search history for privacy-sensitive sections (never writes to disk)."""

    def __init__(self, *, max_items: int = 8) -> None:
        self._max_items = max(1, int(max_items or 8))
        self._lock = threading.RLock()
        self._items: list[str] = []

    def record(self, query: str) -> list[str]:
        clean = sanitize_search_query(query)
        with self._lock:
            if not clean or not should_record_query(clean):
                return list(self._items)
            cf = clean.casefold()
            rest = [q for q in self._items if q.casefold() != cf]
            self._items = [clean] + rest[: self._max_items - 1]
            return list(self._items)

    def list_recent(self, *, prefix: str = "", limit: int = 8) -> list[str]:
        with self._lock:
            snapshot = list(self._items)
        return _filter_by_prefix(snapshot, prefix, limit)

    def remove(self, query: str) -> list[str]:
        target = sanitize_search_query(query).casefold()
        with self._lock:
            if target:
                self._items = [q for q in self._items if q.casefold() != target]
            return list(self._items)

    def clear(self) -> int:
        with self._lock:
            removed = len(self._items)
            self._items.clear()
            return removed

    def count(self) -> int:
        with self._lock:
            return len(self._items)


_SHARED_STORE_LOCK = threading.Lock()
_SHARED_STORE: SearchHistoryStore | None = None


def shared_search_history_store() -> SearchHistoryStore:
    """Return the process-wide ``SearchHistoryStore`` whose path follows ``settings.app_dir()``."""
    global _SHARED_STORE
    with _SHARED_STORE_LOCK:
        if _SHARED_STORE is None:
            _SHARED_STORE = SearchHistoryStore()
        return _SHARED_STORE


def clear_all_workspace_search_history_report(
    base_dir: Path | str | None = None,
) -> tuple[int, list[str]]:
    """Clear all workspace search histories and return ``(cleared_count, failed_scope_labels)``."""
    total = 0
    failed: list[str] = []
    root = Path(base_dir) if base_dir is not None else Path(_settings.app_dir())

    # 1. Unified SearchHistoryStore
    try:
        store = SearchHistoryStore(base_dir=root) if base_dir is not None else shared_search_history_store()
        total += int(store.clear() or 0)
    except Exception:
        failed.append("各工作台搜索记录")

    # 2. CinemaStore SQLite search_history table (only open if DB already exists)
    try:
        from .cinema_store import CINEMA_DB_FILENAME, CinemaStore

        cinema_db = root / CINEMA_DB_FILENAME
        if cinema_db.is_file():
            cstore = CinemaStore(base_dir=root)
            try:
                total += len(cstore.list_recent_searches(limit=64))
                cstore.clear_search_history()
            finally:
                cstore.close()
    except Exception:
        failed.append("影院搜索记录")

    # 3. NetdiskSourceStore embedded search history (only touch if JSON already exists)
    try:
        from .netdisk_search_store import STORE_FILENAME as _ND_FILENAME, NetdiskSourceStore

        nd_path = root / _ND_FILENAME
        if nd_path.is_file():
            nstore = NetdiskSourceStore(base_dir=root)
            existing = nstore.load_history()
            if existing:
                total += len(existing)
                nstore.clear_history()
    except Exception:
        failed.append("网盘搜源记录")

    return total, failed


def clear_all_workspace_search_history(base_dir: Path | str | None = None) -> int:
    """Clear SearchHistoryStore, CinemaStore search_history, and NetdiskSourceStore history."""
    total, _failed = clear_all_workspace_search_history_report(base_dir=base_dir)
    return total
