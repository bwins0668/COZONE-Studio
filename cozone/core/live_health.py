"""Small, credential-free health cache for public live channels."""
from __future__ import annotations

import atexit
from dataclasses import dataclass, fields
from enum import Enum
import hashlib
import json
import math
import os
from pathlib import Path
import re
import socket
import tempfile
import threading
import time
import weakref

MAX_HEALTH_RECORDS = 10_000
MAX_HEALTH_FILE_BYTES = 32 * 1024 * 1024
_DEFAULT_FLUSH_DELAY_SEC = 2.5
_URL = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_HTTP_STATUS = re.compile(r"(?<![A-Z0-9])HTTP\s*(\d{3})(?!\d)", re.IGNORECASE)
_BARE_HTTP_STATUS = re.compile(r"(?<![A-Z0-9])(401|403|404|410|451)(?!\d)")
_PREFS_LOCK = threading.RLock()
_STORES_LOCK = threading.Lock()
_LIVE_HEALTH_STORES: weakref.WeakSet[LiveHealthStore] = weakref.WeakSet()


def _flush_all_health_stores() -> None:
    with _STORES_LOCK:
        stores = list(_LIVE_HEALTH_STORES)
    for st in stores:
        try:
            st.flush()
        except Exception:
            pass


atexit.register(_flush_all_health_stores)


class LiveHealthStatus(str, Enum):
    UNKNOWN = "unknown"
    CHECKING = "checking"
    REACHABLE = "reachable"
    VERIFIED = "verified"
    UNSTABLE = "unstable"
    FAILED = "failed"
    RESTRICTED = "restricted"
    AUTH_REQUIRED = "auth_required"


def _number(value, default=0.0):
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return result if math.isfinite(result) else default


def _integer(value, default=0):
    return int(_number(value, default))


def _safe_key(value) -> str:
    text = str(value or "").strip()
    # Keys are opaque catalog IDs. Never accidentally persist a pasted URL as one.
    if not text or len(text) > 256 or _URL.search(text):
        return hashlib.sha256(text.encode("utf-8")).hexdigest()
    return text


def _safe_error(value) -> str:
    text = " ".join(str(value or "").split())
    text = _URL.sub("[链接已省略]", text)
    text = re.sub(r"(?i)\b(cookie|authorization|token|password|账号|密码)\s*[:=]\s*\S+", r"\1=[已省略]", text)
    return text[:256]


@dataclass(frozen=True)
class LiveHealth:
    key: str
    status: LiveHealthStatus = LiveHealthStatus.UNKNOWN
    checked_at: float = 0
    expires_at: float = 0
    latency_ms: int = 0
    fail_count: int = 0
    last_error: str = ""
    resolution: str = ""
    codec: str = ""
    bitrate: int = 0
    verified_at: float = 0

    def is_expired(self, now=None) -> bool:
        current = time.time() if now is None else _number(now)
        return _number(self.expires_at) <= current

    def is_verified(self, now=None) -> bool:
        return self.status == LiveHealthStatus.VERIFIED and not self.is_expired(now)

    def is_candidate(self, now=None) -> bool:
        return self.status in {LiveHealthStatus.VERIFIED, LiveHealthStatus.REACHABLE} and not self.is_expired(now)

    def to_dict(self) -> dict:
        value = self.__dict__.copy()
        value["status"] = self.status.value
        return value

    @classmethod
    def from_dict(cls, value: dict) -> "LiveHealth":
        if not isinstance(value, dict):
            return cls(key="")
        raw = {key: item for key, item in value.items() if key in _HEALTH_FIELDS}
        try:
            status = LiveHealthStatus(raw.get("status", LiveHealthStatus.UNKNOWN.value))
        except (TypeError, ValueError):
            status = LiveHealthStatus.UNKNOWN
        return cls(
            key=_safe_key(raw.get("key", "")),
            status=status,
            checked_at=_number(raw.get("checked_at")),
            expires_at=_number(raw.get("expires_at")),
            latency_ms=max(0, _integer(raw.get("latency_ms"))),
            fail_count=max(0, _integer(raw.get("fail_count"))),
            last_error=_safe_error(raw.get("last_error")),
            resolution=str(raw.get("resolution") or "")[:64],
            codec=str(raw.get("codec") or "")[:128],
            bitrate=max(0, _integer(raw.get("bitrate"))),
            verified_at=_number(raw.get("verified_at")),
        )


_HEALTH_FIELDS: frozenset[str] = frozenset(item.name for item in fields(LiveHealth))


def _sanitize_record(record: LiveHealth) -> LiveHealth:
    status = record.status if isinstance(record.status, LiveHealthStatus) else LiveHealthStatus.UNKNOWN
    return LiveHealth(
        key=_safe_key(record.key),
        status=status,
        checked_at=_number(record.checked_at),
        expires_at=_number(record.expires_at),
        latency_ms=max(0, _integer(record.latency_ms)),
        fail_count=max(0, _integer(record.fail_count)),
        last_error=_safe_error(record.last_error),
        resolution=str(record.resolution or "")[:64],
        codec=str(record.codec or "")[:128],
        bitrate=max(0, _integer(record.bitrate)),
        verified_at=_number(record.verified_at),
    )


def default_health_path() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    return (Path(base) if base else Path.home() / "AppData" / "Local") / "COZONE" / "live-health.json"


def default_prefs_path() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    return (Path(base) if base else Path.home() / "AppData" / "Local") / "COZONE" / "live-prefs.json"


def load_live_prefs(path: str | Path | None = None) -> dict:
    try:
        target = Path(path) if path is not None else default_prefs_path()
        value = json.loads(target.read_text("utf-8-sig"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
        return {}


def save_live_prefs(prefs: dict, path: str | Path | None = None) -> None:
    target = Path(path) if path is not None else default_prefs_path()
    patch = dict(prefs) if isinstance(prefs, dict) else {}
    with _PREFS_LOCK:
        merged = load_live_prefs(target)
        merged.update(patch)
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=target.parent,
                prefix=target.name + ".", suffix=".tmp", delete=False
            ) as handle:
                temporary = Path(handle.name)
                json.dump(merged, handle, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                handle.write("\n")
                handle.flush()
            os.replace(temporary, target)
            temporary = None
        except OSError:
            pass
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass


class LiveHealthStore:
    """Thread-safe in-memory state with coalesced, atomic, bounded JSON persistence."""

    def __init__(self, path: str | Path | None = None, *, flush_delay_sec: float | None = None):
        self.path = Path(path) if path is not None else default_health_path()
        self._lock = threading.RLock()
        self._io_lock = threading.Lock()
        self._records: dict[str, LiveHealth] = {}
        self._favorites: set[str] = set()
        self._dirty = False
        self._closed = False
        self._flush_timer: threading.Timer | None = None
        if flush_delay_sec is None:
            self._flush_delay_sec = 0.0 if os.environ.get("PYTEST_CURRENT_TEST") else _DEFAULT_FLUSH_DELAY_SEC
        else:
            self._flush_delay_sec = max(0.0, float(flush_delay_sec))
        with _STORES_LOCK:
            _LIVE_HEALTH_STORES.add(self)
        self._load()

    @property
    def _data(self) -> dict[str, LiveHealth]:
        return self._records

    def _load(self) -> None:
        try:
            with self.path.open("rb") as handle:
                raw = handle.read(MAX_HEALTH_FILE_BYTES + 1)
            if len(raw) > MAX_HEALTH_FILE_BYTES:
                return
            value = json.loads(raw.decode("utf-8-sig"))
        except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
            return
        if not isinstance(value, dict):
            return
        records = value.get("records", {})
        if isinstance(records, dict) and len(records) <= MAX_HEALTH_RECORDS:
            valid = []
            for key, raw in records.items():
                if not isinstance(raw, dict):
                    continue
                record = LiveHealth.from_dict({**raw, "key": raw.get("key") or key})
                valid.append(record)
            valid.sort(key=lambda item: (item.checked_at, item.key), reverse=True)
            self._records = {item.key: item for item in valid[:MAX_HEALTH_RECORDS]}
        favorites = value.get("favorites", [])
        if isinstance(favorites, list) and len(favorites) <= MAX_HEALTH_RECORDS:
            self._favorites = {_safe_key(item) for item in favorites if isinstance(item, str)}

    def _build_payload_locked(self) -> dict:
        records = sorted(self._records.values(), key=lambda item: (item.checked_at, item.key), reverse=True)
        serialized: dict[str, dict] = {}
        for item in records[:MAX_HEALTH_RECORDS]:
            row = item.__dict__.copy()
            row["status"] = item.status.value
            serialized[item.key] = row
        return {
            "version": 1,
            "records": serialized,
            "favorites": sorted(self._favorites),
        }

    def _write_payload_unlocked(self, payload: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.path.parent,
                prefix=self.path.name + ".", suffix=".tmp", delete=False
            ) as handle:
                temporary = Path(handle.name)
                json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                handle.write("\n")
                handle.flush()
            os.replace(temporary, self.path)
            temporary = None
        except OSError:
            pass
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass

    def _persist_locked(self) -> None:
        payload = self._build_payload_locked()
        self._dirty = False
        self._write_payload_unlocked(payload)

    def _schedule_flush_locked(self) -> bool:
        """Mark dirty and either request immediate flush or coalesce onto background timer."""
        self._dirty = True
        if self._flush_delay_sec <= 0.0 or self._closed:
            return True
        if self._flush_timer is None:
            timer = threading.Timer(self._flush_delay_sec, self._on_flush_timer)
            timer.daemon = True
            self._flush_timer = timer
            timer.start()
        return False

    def _on_flush_timer(self) -> None:
        try:
            self.flush()
        except Exception:
            pass

    def flush(self) -> None:
        """Persist any dirty in-memory state to disk atomically (zero os.fsync stall)."""
        with self._io_lock:
            with self._lock:
                timer = self._flush_timer
                self._flush_timer = None
                if timer is not None:
                    timer.cancel()
                if not self._dirty:
                    return
                payload = self._build_payload_locked()
                self._dirty = False
            self._write_payload_unlocked(payload)

    def close(self) -> None:
        """Cancel pending background timer and synchronously flush dirty state."""
        with self._lock:
            self._closed = True
            timer = self._flush_timer
            self._flush_timer = None
            if timer is not None:
                timer.cancel()
        self.flush()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def get(self, key) -> LiveHealth:
        safe = _safe_key(key)
        with self._lock:
            return self._records.get(safe, LiveHealth(key=safe))

    def all(self) -> dict[str, LiveHealth]:
        with self._lock:
            return dict(self._records)

    def update(self, record: LiveHealth) -> None:
        self.update_many((record,))

    def update_many(self, records) -> None:
        cleaned: list[LiveHealth] = []
        for record in records:
            if not isinstance(record, LiveHealth):
                raise TypeError("record must be LiveHealth")
            cleaned.append(_sanitize_record(record))
        if not cleaned:
            return
        with self._lock:
            for clean in cleaned:
                self._records[clean.key] = clean
            if len(self._records) > MAX_HEALTH_RECORDS:
                ordered = sorted(self._records.values(), key=lambda item: (item.checked_at, item.key), reverse=True)
                self._records = {item.key: item for item in ordered[:MAX_HEALTH_RECORDS]}
            flush_now = self._schedule_flush_locked()
        if flush_now:
            self.flush()

    def remove(self, key) -> None:
        safe = _safe_key(key)
        with self._lock:
            if safe not in self._records:
                return
            del self._records[safe]
            flush_now = self._schedule_flush_locked()
        if flush_now:
            self.flush()

    def prune(self, now=None) -> None:
        current = time.time() if now is None else _number(now)
        with self._lock:
            expired = [key for key, record in self._records.items() if record.is_expired(current)]
            if not expired:
                return
            for key in expired:
                del self._records[key]
            flush_now = self._schedule_flush_locked()
        if flush_now:
            self.flush()

    def is_favorite(self, key) -> bool:
        safe = _safe_key(key)
        with self._lock:
            return safe in self._favorites

    def toggle_favorite(self, key) -> bool:
        safe = _safe_key(key)
        with self._lock:
            if safe in self._favorites:
                self._favorites.remove(safe)
                favorite = False
            else:
                self._favorites.add(safe)
                favorite = True
            flush_now = self._schedule_flush_locked()
        if flush_now:
            self.flush()
        return favorite

    def favorites(self) -> set[str]:
        with self._lock:
            return set(self._favorites)


def classify_live_failure(
    http_status: int | None = None, error: BaseException | str | None = None
) -> tuple[LiveHealthStatus, str]:
    """Return a safe, localized failure category without echoing remote text."""
    if http_status is None and error is not None:
        raw_error = str(error)
        match = _HTTP_STATUS.search(raw_error) or _BARE_HTTP_STATUS.search(raw_error)
        if match:
            http_status = int(match.group(1))
    if http_status is not None:
        try:
            status = int(http_status)
        except (TypeError, ValueError, OverflowError):
            status = 0
        if status == 401:
            return LiveHealthStatus.AUTH_REQUIRED, "需要登录或鉴权"
        if status in {403, 451}:
            return LiveHealthStatus.RESTRICTED, "内容受地区或权限限制"
        if status in {404, 410}:
            return LiveHealthStatus.FAILED, "频道不存在或已下线"
        return LiveHealthStatus.FAILED, "频道请求失败"
    text = str(error or "").casefold()
    if isinstance(error, (TimeoutError, socket.timeout)) or any(
        word in text for word in ("timed out", "timeout", "超时")
    ):
        return LiveHealthStatus.FAILED, "频道请求超时"
    return LiveHealthStatus.FAILED, "频道连接失败"
