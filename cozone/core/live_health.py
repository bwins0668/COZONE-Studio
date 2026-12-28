"""Small, credential-free health cache for public live channels."""
from __future__ import annotations

import atexit
from collections.abc import Iterable
from dataclasses import dataclass, fields
from enum import Enum
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import socket
import tempfile
import threading
import time
import weakref

from . import durable

_LOG = logging.getLogger(__name__)

MAX_HEALTH_RECORDS = 10_000
MAX_HEALTH_FILE_BYTES = 32 * 1024 * 1024
MAX_PREFS_FILE_BYTES = 2 * 1024 * 1024
LOCAL_MEASURED_LABEL = "本机实测"
UNPROBED_LABEL = "未测速"
LATENCY_FAST_MAX_MS = 300
LATENCY_MEDIUM_MAX_MS = 900
_DEFAULT_FLUSH_DELAY_SEC = 2.5
_URL = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
_HTTP_STATUS = re.compile(r"(?<![A-Z0-9])HTTP\s*(\d{3})(?!\d)", re.IGNORECASE)
_BARE_HTTP_STATUS = re.compile(r"(?<![A-Z0-9])(401|403|404|410|451)(?!\d)")
_PREFS_LOCK = threading.RLock()
_STORES_LOCK = threading.Lock()
_LIVE_HEALTH_STORES: weakref.WeakSet[LiveHealthStore] = weakref.WeakSet()
_PATH_LOCKS_GUARD = threading.Lock()
_PATH_WRITE_LOCKS: dict[str, threading.Lock] = {}
_MAX_PATH_WRITE_LOCKS = 128


def _path_write_lock(target: Path) -> threading.Lock:
    key = os.path.normcase(os.path.abspath(os.fspath(target)))
    with _PATH_LOCKS_GUARD:
        lock = _PATH_WRITE_LOCKS.get(key)
        if lock is None:
            if len(_PATH_WRITE_LOCKS) >= _MAX_PATH_WRITE_LOCKS:
                for k, existing in list(_PATH_WRITE_LOCKS.items()):
                    if not existing.locked():
                        _PATH_WRITE_LOCKS.pop(k, None)
                        if len(_PATH_WRITE_LOCKS) < _MAX_PATH_WRITE_LOCKS:
                            break
            lock = threading.Lock()
            _PATH_WRITE_LOCKS[key] = lock
        return lock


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
    # Keys are opaque catalog IDs. Never accidentally persist a pasted URL or control chars as one.
    if not text or len(text) > 256 or _URL.search(text) or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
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
    tested_at: float | None = None

    def __post_init__(self) -> None:
        if self.tested_at is None:
            checked = _number(self.checked_at)
            latency = max(0, _integer(self.latency_ms))
            inferred = (
                checked
                if (
                    checked > 0
                    and latency > 0
                    and self.status not in {LiveHealthStatus.UNKNOWN, LiveHealthStatus.CHECKING}
                )
                else 0.0
            )
            object.__setattr__(self, "tested_at", inferred)
        else:
            object.__setattr__(self, "tested_at", max(0.0, _number(self.tested_at)))

    @property
    def is_tested(self) -> bool:
        return _number(self.tested_at) > 0

    @property
    def has_local_latency(self) -> bool:
        return _number(self.tested_at) > 0 and _integer(self.latency_ms) > 0

    def latency_source_label(self) -> str:
        return LOCAL_MEASURED_LABEL if self.has_local_latency else UNPROBED_LABEL

    def latency_tier(self) -> str:
        if not self.has_local_latency:
            return "unprobed"
        lat = _integer(self.latency_ms)
        if lat <= LATENCY_FAST_MAX_MS:
            return "fast"
        if lat <= LATENCY_MEDIUM_MAX_MS:
            return "medium"
        return "slow"

    def latency_display(self, *, include_source: bool = True) -> str:
        if not self.has_local_latency:
            return UNPROBED_LABEL
        lat = _integer(self.latency_ms)
        return f"{LOCAL_MEASURED_LABEL} {lat}ms" if include_source else f"{lat}ms"

    def is_expired(self, now=None) -> bool:
        current = time.time() if now is None else _number(now)
        return _number(self.expires_at) <= current

    def is_verified(self, now=None) -> bool:
        return self.status == LiveHealthStatus.VERIFIED and not self.is_expired(now)

    def is_candidate(self, now=None) -> bool:
        return self.status in {LiveHealthStatus.VERIFIED, LiveHealthStatus.REACHABLE} and not self.is_expired(now)

    def is_dead(self, now=None) -> bool:
        return (
            not self.is_expired(now)
            and self.status in {
                LiveHealthStatus.FAILED,
                LiveHealthStatus.RESTRICTED,
                LiveHealthStatus.AUTH_REQUIRED,
            }
        )

    def failover_sort_key(self, now=None, *, default_order: int = 0) -> tuple[int, int, int, int, int]:
        """Rank key for multi-line failover: healthy lowest-latency first, unprobed next, dead links last."""
        order = int(default_order)
        if self.is_expired(now) or self.status in {LiveHealthStatus.UNKNOWN, LiveHealthStatus.CHECKING}:
            return (1, 0, 999_999, 0, order)
        lat = _integer(self.latency_ms)
        eff_lat = lat if lat > 0 else 999_999
        fails = max(0, _integer(self.fail_count))
        if self.status in {LiveHealthStatus.VERIFIED, LiveHealthStatus.REACHABLE}:
            status_tie = 0 if self.status == LiveHealthStatus.VERIFIED else 1
            return (0, fails, eff_lat, status_tie, order)
        if self.status == LiveHealthStatus.UNSTABLE:
            return (2, fails, eff_lat, 0, order)
        dead_rank = {
            LiveHealthStatus.FAILED: 0,
            LiveHealthStatus.RESTRICTED: 1,
            LiveHealthStatus.AUTH_REQUIRED: 2,
        }.get(self.status, 3)
        return (3, dead_rank, fails, eff_lat, order)

    def to_dict(self) -> dict:
        value = self.__dict__.copy()
        value["status"] = self.status.value
        value["tested_at"] = max(0.0, _number(self.tested_at))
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
        tested_at = max(0.0, _number(raw.get("tested_at"))) if "tested_at" in raw else 0.0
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
            tested_at=tested_at,
        )


def format_latency_badge(latency_ms: int, tested_at: float) -> tuple[str, str]:
    """Return ``(badge_text, tier)`` distinguishing local measured latency from unprobed."""
    lat = max(0, _integer(latency_ms))
    ts = max(0.0, _number(tested_at))
    if ts <= 0.0 or lat <= 0:
        return UNPROBED_LABEL, "unprobed"
    if lat <= LATENCY_FAST_MAX_MS:
        return f"{lat}ms", "fast"
    if lat <= LATENCY_MEDIUM_MAX_MS:
        return f"{lat}ms", "medium"
    return f"{lat}ms", "slow"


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
        tested_at=max(0.0, _number(record.tested_at)),
    )


def default_health_path() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    return (Path(base) if base else Path.home() / "AppData" / "Local") / "COZONE" / "live-health.json"


def default_prefs_path() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    return (Path(base) if base else Path.home() / "AppData" / "Local") / "COZONE" / "live-prefs.json"


def _atomic_write_json(target: Path, payload: dict) -> tuple[bool, str]:
    """Serialize ``payload`` to a sibling temp file and atomically swap into ``target``."""
    try:
        serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"
    except (TypeError, ValueError) as exc:
        err = _safe_error(exc)
        _LOG.warning("Live JSON serialization failed for %s: %s", target.name, err)
        return False, err
    path_lock = _path_write_lock(target)
    temporary = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=target.parent,
            prefix=target.name + ".",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            handle.write(serialized)
            handle.flush()
        waits = durable._waits(durable.BACKGROUND_RETRIES, durable.BACKGROUND_MAX_WAIT)
        for attempt in range(len(waits) + 1):
            should_retry = False
            with path_lock:
                try:
                    os.replace(temporary, target)
                    break
                except OSError as exc:
                    if attempt >= len(waits) or not durable.is_busy(exc):
                        raise
                    should_retry = True
            if should_retry:
                time.sleep(waits[attempt])
        temporary = None
        return True, ""
    except OSError as exc:
        err = _safe_error(exc)
        _LOG.warning("Live atomic JSON write failed for %s: %s", target.name, err)
        return False, err
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def load_live_prefs(path: str | Path | None = None) -> dict:
    try:
        target = Path(path) if path is not None else default_prefs_path()
        with target.open("rb") as handle:
            raw = handle.read(MAX_PREFS_FILE_BYTES + 1)
        if len(raw) > MAX_PREFS_FILE_BYTES:
            return {}
        value = json.loads(raw.decode("utf-8-sig"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
        return {}


def save_live_prefs(prefs: dict, path: str | Path | None = None) -> bool:
    target = Path(path) if path is not None else default_prefs_path()
    patch = dict(prefs) if isinstance(prefs, dict) else {}
    with _PREFS_LOCK:
        merged = load_live_prefs(target)
        merged.update(patch)
        ok, _err = _atomic_write_json(target, merged)
        return ok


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
        self.last_write_error: str = ""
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
            valid.sort(key=lambda item: (max(item.checked_at, _number(item.tested_at)), item.key), reverse=True)
            self._records = {item.key: item for item in valid[:MAX_HEALTH_RECORDS]}
        favorites = value.get("favorites", [])
        if isinstance(favorites, list):
            loaded_favorites: set[str] = set()
            for item in favorites:
                if not isinstance(item, str):
                    continue
                cleaned = item.strip()
                if not cleaned:
                    continue
                loaded_favorites.add(_safe_key(cleaned))
                if len(loaded_favorites) >= MAX_HEALTH_RECORDS:
                    break
            self._favorites = loaded_favorites

    def _build_payload_locked(self) -> dict:
        records = sorted(
            self._records.values(),
            key=lambda item: (max(item.checked_at, _number(item.tested_at)), item.key),
            reverse=True,
        )
        serialized: dict[str, dict] = {}
        for item in records[:MAX_HEALTH_RECORDS]:
            serialized[item.key] = item.to_dict()
        return {
            "version": 1,
            "records": serialized,
            "favorites": sorted(self._favorites)[:MAX_HEALTH_RECORDS],
        }

    def _write_payload_unlocked(self, payload: dict) -> bool:
        ok, err = _atomic_write_json(self.path, payload)
        with self._lock:
            self.last_write_error = "" if ok else err
        return ok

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

    def flush(self) -> bool:
        """Persist any dirty in-memory state to disk atomically (zero os.fsync stall)."""
        with self._io_lock:
            with self._lock:
                timer = self._flush_timer
                self._flush_timer = None
                if timer is not None:
                    timer.cancel()
                if not self._dirty:
                    return True
                payload = self._build_payload_locked()
                self._dirty = False
            ok = self._write_payload_unlocked(payload)
            if not ok:
                with self._lock:
                    self._dirty = True
            return ok

    def save_atomic(self) -> bool:
        """Force an immediate atomic JSON state save (temp file + os.replace) regardless of flush delay."""
        with self._io_lock:
            with self._lock:
                timer = self._flush_timer
                self._flush_timer = None
                if timer is not None:
                    timer.cancel()
                payload = self._build_payload_locked()
                self._dirty = False
            ok = self._write_payload_unlocked(payload)
            if not ok:
                with self._lock:
                    self._dirty = True
            return ok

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

    def record_probe(
        self,
        key,
        *,
        status: LiveHealthStatus,
        latency_ms: int = 0,
        tested_at: float | None = None,
        ttl_sec: float = 900.0,
        resolution: str = "",
        codec: str = "",
        bitrate: int = 0,
        last_error: str = "",
    ) -> LiveHealth:
        """Record a local channel probe with an explicit ``tested_at`` timestamp and persist atomically."""
        safe = _safe_key(key)
        ts = time.time() if tested_at is None else max(0.0, _number(tested_at))
        prev = self.get(safe)
        is_fail = status in {
            LiveHealthStatus.FAILED,
            LiveHealthStatus.UNSTABLE,
            LiveHealthStatus.RESTRICTED,
            LiveHealthStatus.AUTH_REQUIRED,
        }
        fail_count = (prev.fail_count + 1) if is_fail else 0
        verified_at = ts if status == LiveHealthStatus.VERIFIED else prev.verified_at
        record = _sanitize_record(
            LiveHealth(
                key=safe,
                status=status,
                checked_at=ts,
                expires_at=ts + max(0.0, _number(ttl_sec, 900.0)),
                latency_ms=max(0, _integer(latency_ms)),
                fail_count=fail_count,
                last_error=_safe_error(last_error) if is_fail else "",
                resolution=str(resolution or prev.resolution)[:64],
                codec=str(codec or prev.codec)[:128],
                bitrate=max(0, _integer(bitrate)) or prev.bitrate,
                verified_at=verified_at,
                tested_at=ts,
            )
        )
        self.update(record)
        return record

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

    def apply_probe_results(self, results, *, flush_immediately: bool = True) -> tuple[LiveHealth, ...]:
        """Merge probe results against previous health state and persist atomically."""
        items = tuple(results)
        if not items:
            return ()
        applied: list[LiveHealth] = []
        with self._lock:
            for item in items:
                if isinstance(item, LiveHealth):
                    clean = _sanitize_record(item)
                elif hasattr(item, "to_health") and callable(item.to_health):
                    raw_key = getattr(item, "key", "")
                    if not str(raw_key or "").strip():
                        continue
                    prev = self._records.get(_safe_key(raw_key))
                    clean = _sanitize_record(item.to_health(prev))
                else:
                    raise TypeError("result must be LiveHealth or provide to_health(previous)")
                if not clean.key:
                    continue
                self._records[clean.key] = clean
                applied.append(clean)
            if not applied:
                return ()
            if len(self._records) > MAX_HEALTH_RECORDS:
                ordered = sorted(
                    self._records.values(),
                    key=lambda rec: (max(rec.checked_at, _number(rec.tested_at)), rec.key),
                    reverse=True,
                )
                self._records = {rec.key: rec for rec in ordered[:MAX_HEALTH_RECORDS]}
            if flush_immediately:
                self._dirty = True
                flush_now = True
            else:
                flush_now = self._schedule_flush_locked()
        if flush_now:
            self.save_atomic()
        return tuple(applied)

    def rank_key(self, key, *, now=None, default_order: int = 0) -> tuple[int, int, int, int, int]:
        """Return failover/latency ranking tuple for *key* from current stored health."""
        return self.get(key).failover_sort_key(now=now, default_order=default_order)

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

    @staticmethod
    def _normalize_favorite_keys(channel_keys: Iterable[str] | None) -> list[str]:
        if channel_keys is None:
            return []
        if isinstance(channel_keys, (str, bytes)):
            raise TypeError("channel_keys must be an iterable of channel key strings, not str or bytes")
        seen: set[str] = set()
        cleaned: list[str] = []
        for item in channel_keys:
            if not isinstance(item, str):
                continue
            text = item.strip()
            if not text:
                continue
            safe = _safe_key(text)
            if safe not in seen:
                seen.add(safe)
                cleaned.append(safe)
        return cleaned

    def favorites(self) -> set[str]:
        with self._lock:
            return set(self._favorites)

    def export_favorites(self) -> list[str]:
        """Return a deterministic sorted list of favorite channel keys."""
        with self._lock:
            return sorted(self._favorites)

    def set_favorites(self, channel_keys: Iterable[str] | None, *, merge: bool = False) -> int:
        """Atomically replace (or merge when ``merge=True``) favorite channel keys.

        Existing channel health/latency records are preserved untouched.
        Returns the resulting number of stored favorite keys.
        """
        cleaned = self._normalize_favorite_keys(channel_keys)
        with self._lock:
            if merge:
                updated = set(self._favorites)
                for key in cleaned:
                    if len(updated) >= MAX_HEALTH_RECORDS:
                        break
                    updated.add(key)
            else:
                updated = set(cleaned[:MAX_HEALTH_RECORDS])
            self._favorites = updated
            self._dirty = True
            count = len(updated)
        self.save_atomic()
        return count

    def merge_favorites(self, channel_keys: Iterable[str] | None) -> int:
        """Atomically merge ``channel_keys`` into stored favorites without altering health records."""
        return self.set_favorites(channel_keys, merge=True)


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
