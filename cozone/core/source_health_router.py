"""Thread-safe adaptive EWMA source health router and half-open circuit breaker.

Tracks per-``(namespace, source_id)`` rolling EWMA latency, success rate, recent
HTTP status code, consecutive hard failures, soft empty-shell payload penalties,
and a 15-minute half-open circuit cooldown across Studio workspaces (``cinema``,
``ebook``, ``music``, ``netdisk``, ``live``, ``vhub``, ``comic``).

Routing and wave splitting only re-order or temporarily skip cooling sources in
memory; user source configurations are never mutated or deleted.  Telemetry is
persisted atomically in a throttled, fault-tolerant manner via
``durable.atomic_write_json`` to ``app_dir() / "source_health_telemetry.json"``
without ever recording full URLs or embedded credentials/tokens.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
import errno
import hashlib
import math
from pathlib import Path
import re
import threading
import time
from typing import Any

from . import durable
from .settings import app_dir

WORKSPACE_NAMESPACES: tuple[str, ...] = (
    "cinema",
    "ebook",
    "music",
    "netdisk",
    "live",
    "vhub",
    "comic",
)

TELEMETRY_FILENAME = "source_health_telemetry.json"
TELEMETRY_SCHEMA_VERSION = 1

CLOCK_EPSILON: float = 1e-6
DEFAULT_EWMA_ALPHA: float = 0.35
DEFAULT_EXPLORATION_EWMA_MS: float = 450.0
DEFAULT_COOLDOWN_SECONDS: float = 15.0 * 60.0  # 900.0s (15 minutes)
DEFAULT_MAX_COOLDOWN_MULTIPLIER: float = 4.0   # 4x cap = 3600.0s (60 minutes)
DEFAULT_SLOW_LATENCY_MS: float = 1500.0        # slow-source demotion threshold
DEFAULT_HARD_FAIL_THRESHOLD: int = 2
DEFAULT_SAVE_INTERVAL_S: float = 0.25
DEFAULT_EMPTY_SHELL_MAX_BYTES: int = 24
MAX_TRACKED_SOURCES_PER_NAMESPACE: int = 1024

HARD_FAILURE_STATUS_CODES: frozenset[int] = frozenset({403, 404, 410})
TIMEOUT_STATUS_CODES: frozenset[int] = frozenset({408, 504, 522, 524})

_MIN_LATENCY_MS: float = 1.0
_MAX_LATENCY_MS: float = 60_000.0
_MAX_COUNTER: int = 1_000_000_000

_CLEAN_NAMESPACE_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,31}$")
_CLEAN_SOURCE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}$")
_URL_SCHEME_PREFIX_RE = re.compile(r"^(?:https?|ftp|file|ws|wss|magnet):", re.IGNORECASE)
_SENSITIVE_TOKEN_RE = re.compile(
    r"(?:://|[/?&=#@\\]|token|secret|passwd|password|apikey|api_key|auth|bearer|cookie|sessdata)",
    re.IGNORECASE,
)
_REFUSED_TEXT_RE = re.compile(
    r"(?:connection\s*refused|econnrefused|winerror\s*10061|errno\s*111|积极拒绝|明确拒连|拒连)",
    re.IGNORECASE,
)
_TRANSPORT_ERR_TEXT_RE = re.compile(
    r"(?:connectionerror|readtimeout|connecttimeout|timeout|timed\s*out|connection\s*(?:reset|aborted|error)|"
    r"nameresolutionerror|maxretryerror|newconnectionerror|eof\s*occurred|sslerror)",
    re.IGNORECASE,
)


def _clamp_int(value: object, default: int = 0, *, low: int = 0, high: int = _MAX_COUNTER) -> int:
    if isinstance(value, bool):
        return default
    try:
        num = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return default
    return min(high, max(low, num))


def _clamp_float(value: object, default: float = 0.0, *, low: float = 0.0, high: float = 1e12) -> float:
    if isinstance(value, bool):
        return default
    try:
        num = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return default
    if not math.isfinite(num):
        return default
    return min(high, max(low, num))


def normalize_namespace(namespace: object, *, default: str = "cinema") -> str:
    """Normalize a workspace namespace identifier into a clean lowercase token."""
    raw = str(namespace or "").strip().lower()
    if not raw:
        return default
    if _CLEAN_NAMESPACE_RE.fullmatch(raw):
        return raw
    cleaned = re.sub(r"[^a-z0-9_.-]+", "_", raw).strip("_.-")[:32]
    return cleaned if cleaned and _CLEAN_NAMESPACE_RE.fullmatch(cleaned) else default


def sanitize_source_key(source_id: object) -> str:
    """Map *source_id* to a privacy-safe telemetry key.

    Plain opaque identifiers (e.g. ``maccms_ffzy``, ``bilibili``, ``legado:01``)
    are preserved verbatim.  Any string resembling a URL, filesystem path, or
    carrying query/credential characters (``://``, ``?``, ``&``, ``=``, ``@``,
    ``/``, ``\\``, ``token``, etc.) is hashed via SHA-256 so private URLs and
    secret tokens are never stored in memory keys or written to disk.
    """
    raw = str(source_id or "").strip()
    if not raw:
        return ""
    if (
        _CLEAN_SOURCE_ID_RE.fullmatch(raw)
        and not _URL_SCHEME_PREFIX_RE.match(raw)
        and not _SENSITIVE_TOKEN_RE.search(raw)
    ):
        return raw
    digest = hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:16]
    return f"sha256:{digest}"


def is_empty_shell_payload(
    payload: bytes | bytearray | memoryview | str | None,
    *,
    max_shell_bytes: int = DEFAULT_EMPTY_SHELL_MAX_BYTES,
) -> bool:
    """Return ``True`` when an HTTP 200 payload is empty or a <=24B empty shell."""
    if payload is None:
        return True
    if isinstance(payload, str):
        raw = payload.encode("utf-8", "replace")
    else:
        raw = bytes(payload)
    stripped = raw.strip()
    limit = max(0, int(max_shell_bytes))
    if len(stripped) <= limit:
        return True
    if stripped in (b"{}", b"[]", b"null", b'""'):
        return True
    return False


def _iter_exception_chain(error: BaseException, *, max_depth: int = 6):
    cur: BaseException | None = error
    seen: set[int] = set()
    depth = 0
    while cur is not None and id(cur) not in seen and depth < max_depth:
        seen.add(id(cur))
        yield cur
        depth += 1
        nxt = cur.__cause__ or cur.__context__
        if nxt is None and cur.args:
            first = cur.args[0]
            if isinstance(first, BaseException):
                nxt = first
        cur = nxt


def _is_explicit_connection_refused(error: BaseException | str | None) -> bool:
    """Detect explicit TCP/OS connection refusal (e.g. ECONNREFUSED / WinError 10061)."""
    if error is None:
        return False
    if isinstance(error, BaseException):
        for item in _iter_exception_chain(error):
            if isinstance(item, ConnectionRefusedError):
                return True
            if getattr(item, "errno", None) == errno.ECONNREFUSED:
                return True
            if getattr(item, "winerror", None) == 10061:
                return True
            cls_name = type(item).__name__
            if "ConnectionRefused" in cls_name:
                return True
            if _REFUSED_TEXT_RE.search(str(item)):
                return True
        return False
    return bool(_REFUSED_TEXT_RE.search(str(error)))


def _is_hard_transport_error(error: BaseException | str | None) -> bool:
    """Detect ConnectionError / ReadTimeout / ConnectTimeout failures."""
    if error is None:
        return False
    if _is_explicit_connection_refused(error):
        return True
    if isinstance(error, BaseException):
        for item in _iter_exception_chain(error):
            if isinstance(item, (ConnectionError, TimeoutError)):
                return True
            cls_name = type(item).__name__
            if _TRANSPORT_ERR_TEXT_RE.search(cls_name) or _TRANSPORT_ERR_TEXT_RE.search(str(item)):
                return True
        return False
    return bool(_TRANSPORT_ERR_TEXT_RE.search(str(error)))


@dataclass
class _SourceRecord:
    ewma_ms: float = DEFAULT_EXPLORATION_EWMA_MS
    ewma_initialized: bool = False
    ok_count: int = 0
    total_count: int = 0
    hard_fail_count: int = 0
    soft_fail_count: int = 0
    empty_payload_count: int = 0
    consecutive_hard_failures: int = 0
    soft_fail_streak: int = 0
    last_status: int = 0
    cooldown_until: float = 0.0
    trip_count: int = 0
    consecutive_trips: int = 0
    updated_at: float = 0.0

    @property
    def success_rate(self) -> float:
        if self.total_count <= 0:
            return 1.0
        return max(0.0, min(1.0, self.ok_count / self.total_count))

    def is_cooling(self, now: float) -> bool:
        return self.cooldown_until > 0.0 and (self.cooldown_until - now) > CLOCK_EPSILON

    def is_half_open(self, now: float) -> bool:
        return self.cooldown_until > 0.0 and (self.cooldown_until - now) <= CLOCK_EPSILON

    def state_at(self, now: float) -> str:
        if self.is_cooling(now):
            return "cooling"
        if self.is_half_open(now):
            return "half_open"
        if self.consecutive_hard_failures > 0 or self.soft_fail_streak > 0 or (
            self.total_count > 0 and self.ok_count == 0
        ):
            return "degraded"
        return "healthy"

    def to_dict(self) -> dict[str, Any]:
        return {
            "ewma_ms": round(self.ewma_ms, 2),
            "ewma_initialized": bool(self.ewma_initialized),
            "ok_count": int(self.ok_count),
            "total_count": int(self.total_count),
            "hard_fail_count": int(self.hard_fail_count),
            "soft_fail_count": int(self.soft_fail_count),
            "empty_payload_count": int(self.empty_payload_count),
            "consecutive_hard_failures": int(self.consecutive_hard_failures),
            "soft_fail_streak": int(self.soft_fail_streak),
            "last_status": int(self.last_status),
            "cooldown_until": round(self.cooldown_until, 6),
            "trip_count": int(self.trip_count),
            "consecutive_trips": int(self.consecutive_trips),
            "updated_at": round(self.updated_at, 3),
        }

    @classmethod
    def from_dict(cls, raw: object, *, now: float, max_cooldown: float) -> _SourceRecord | None:
        if not isinstance(raw, dict):
            return None
        ok_count = _clamp_int(raw.get("ok_count"), 0)
        hard_fail_count = _clamp_int(raw.get("hard_fail_count"), 0)
        soft_fail_count = _clamp_int(raw.get("soft_fail_count"), 0)
        min_total = ok_count + hard_fail_count + soft_fail_count
        total_count = max(min_total, _clamp_int(raw.get("total_count"), min_total))
        ewma_init = bool(raw.get("ewma_initialized", total_count > 0))
        ewma_ms = _clamp_float(
            raw.get("ewma_ms"),
            DEFAULT_EXPLORATION_EWMA_MS,
            low=_MIN_LATENCY_MS,
            high=_MAX_LATENCY_MS,
        )
        raw_cd = _clamp_float(raw.get("cooldown_until"), 0.0, low=0.0, high=1e12)
        if raw_cd > 0.0:
            cooldown_until = min(raw_cd, now + max_cooldown)
        else:
            cooldown_until = 0.0
        trip_count = _clamp_int(raw.get("trip_count"), 0)
        if "consecutive_trips" in raw:
            consecutive_trips = _clamp_int(raw.get("consecutive_trips"), 0, high=10_000)
        else:
            consecutive_trips = min(trip_count, 10) if cooldown_until > 0.0 else 0
        return cls(
            ewma_ms=ewma_ms,
            ewma_initialized=ewma_init,
            ok_count=ok_count,
            total_count=total_count,
            hard_fail_count=hard_fail_count,
            soft_fail_count=soft_fail_count,
            empty_payload_count=_clamp_int(raw.get("empty_payload_count"), 0),
            consecutive_hard_failures=_clamp_int(raw.get("consecutive_hard_failures"), 0, high=10_000),
            soft_fail_streak=_clamp_int(raw.get("soft_fail_streak"), 0, high=10_000),
            last_status=_clamp_int(raw.get("last_status"), 0, low=0, high=999),
            cooldown_until=cooldown_until,
            trip_count=trip_count,
            consecutive_trips=consecutive_trips,
            updated_at=_clamp_float(raw.get("updated_at"), 0.0, low=0.0, high=1e12),
        )


class SourceHealthRouter:
    """Adaptive EWMA latency router with 15-minute half-open circuit breaking."""

    def __init__(
        self,
        storage_path: Path | str | None = None,
        *,
        clock: Callable[[], float] | None = None,
        ewma_alpha: float = DEFAULT_EWMA_ALPHA,
        exploration_ewma_ms: float = DEFAULT_EXPLORATION_EWMA_MS,
        cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
        max_cooldown_multiplier: float = DEFAULT_MAX_COOLDOWN_MULTIPLIER,
        slow_latency_ms: float = DEFAULT_SLOW_LATENCY_MS,
        hard_fail_threshold: int = DEFAULT_HARD_FAIL_THRESHOLD,
        save_interval_s: float = DEFAULT_SAVE_INTERVAL_S,
        default_namespace: str = "cinema",
        persist: bool = True,
    ) -> None:
        self._explicit_path: Path | None = Path(storage_path) if storage_path is not None else None
        self._clock: Callable[[], float] = clock or time.time
        self._alpha: float = min(0.95, max(0.05, float(ewma_alpha)))
        self._exploration_ewma_ms: float = min(
            _MAX_LATENCY_MS, max(_MIN_LATENCY_MS, float(exploration_ewma_ms))
        )
        self._cooldown_seconds: float = max(1.0, float(cooldown_seconds))
        self._max_cooldown_multiplier: float = max(1.0, float(max_cooldown_multiplier))
        self._max_cooldown_seconds: float = self._cooldown_seconds * self._max_cooldown_multiplier
        self._slow_latency_ms: float = min(
            _MAX_LATENCY_MS, max(_MIN_LATENCY_MS, float(slow_latency_ms))
        )
        self._hard_fail_threshold: int = max(1, int(hard_fail_threshold))
        self._save_interval_s: float = max(0.0, float(save_interval_s))
        self._default_namespace: str = normalize_namespace(default_namespace)
        self._persist_enabled: bool = bool(persist)

        # Lock hierarchy: _persist_lock -> _lock (never _lock -> _persist_lock).
        self._lock = threading.RLock()
        self._persist_lock = threading.Lock()
        self._records: dict[tuple[str, str], _SourceRecord] = {}
        self._mutation_seq: int = 0
        self._persisted_seq: int = 0
        self._last_save_mono: float = -1e9
        self._loaded: bool = False

        if self._persist_enabled:
            self._ensure_loaded()

    @property
    def telemetry_path(self) -> Path:
        if self._explicit_path is not None:
            return self._explicit_path
        return app_dir() / TELEMETRY_FILENAME

    def _now(self) -> float:
        try:
            val = float(self._clock())
        except Exception:
            return time.time()
        return val if math.isfinite(val) else time.time()

    def _ensure_loaded(self) -> None:
        if self._loaded or not self._persist_enabled:
            return
        with self._persist_lock:
            if self._loaded:
                return
            healed_needed = False
            loaded_records: dict[tuple[str, str], _SourceRecord] = {}
            try:
                target = self.telemetry_path
                res = durable.read_json(
                    target,
                    expect=dict,
                    retries=durable.GUI_RETRIES,
                    max_wait=durable.GUI_MAX_WAIT,
                )
                if res.source in ("bak", "none"):
                    healed_needed = True
                if isinstance(res.data, dict):
                    now = self._now()
                    raw_ns_map = res.data.get("namespaces")
                    if not isinstance(raw_ns_map, dict):
                        # Tolerate flat {namespace: {source_id: {...}}} layouts as well.
                        raw_ns_map = {
                            k: v for k, v in res.data.items() if k != "version" and isinstance(v, dict)
                        }
                        if res.data and not raw_ns_map:
                            healed_needed = True
                    for raw_ns, entries in raw_ns_map.items():
                        if not isinstance(entries, dict):
                            healed_needed = True
                            continue
                        ns = normalize_namespace(raw_ns)
                        count = 0
                        for raw_sid, raw_rec in entries.items():
                            if count >= MAX_TRACKED_SOURCES_PER_NAMESPACE:
                                break
                            skey = sanitize_source_key(raw_sid)
                            if not skey:
                                healed_needed = True
                                continue
                            if skey != str(raw_sid):
                                # Heal any hand-edited URL/token key immediately.
                                healed_needed = True
                            rec = _SourceRecord.from_dict(
                                raw_rec,
                                now=now,
                                max_cooldown=self._max_cooldown_seconds,
                            )
                            if rec is None:
                                healed_needed = True
                                continue
                            loaded_records[(ns, skey)] = rec
                            count += 1
            except Exception:
                loaded_records = {}

            with self._lock:
                for key, rec in loaded_records.items():
                    self._records.setdefault(key, rec)
                self._loaded = True
                if healed_needed:
                    self._mutation_seq += 1

            if healed_needed:
                self._write_snapshot_locked()

    def _serialize_locked(self, now: float) -> dict[str, Any]:
        ns_payload: dict[str, dict[str, Any]] = {}
        for (ns, skey), rec in sorted(self._records.items()):
            bucket = ns_payload.setdefault(ns, {})
            bucket[skey] = rec.to_dict()
        return {
            "version": TELEMETRY_SCHEMA_VERSION,
            "updated_at": round(now, 3),
            "namespaces": ns_payload,
        }

    def _write_snapshot_locked(self) -> bool:
        """Caller MUST hold ``self._persist_lock`` (and NOT ``self._lock``)."""
        if not self._persist_enabled:
            return False
        with self._lock:
            seq = self._mutation_seq
            if seq <= self._persisted_seq:
                return True
            payload = self._serialize_locked(self._now())
        try:
            durable.atomic_write_json(
                self.telemetry_path,
                payload,
                keep_bak=60.0,
                retries=durable.GUI_RETRIES,
                max_wait=durable.GUI_MAX_WAIT,
            )
        except Exception:
            return False
        with self._lock:
            if seq > self._persisted_seq:
                self._persisted_seq = seq
            self._last_save_mono = time.monotonic()
        return True

    def _maybe_persist(self, *, force: bool = False) -> bool:
        if not self._persist_enabled:
            return False
        now_mono = time.monotonic()
        with self._lock:
            if self._mutation_seq <= self._persisted_seq:
                return True
            due = force or (now_mono - self._last_save_mono) >= self._save_interval_s
        if not due:
            return False
        if force:
            with self._persist_lock:
                return self._write_snapshot_locked()
        if not self._persist_lock.acquire(blocking=False):
            return False
        try:
            return self._write_snapshot_locked()
        finally:
            self._persist_lock.release()

    def flush(self) -> bool:
        """Force an immediate atomic write of any unpersisted telemetry changes."""
        if not self._persist_enabled:
            return False
        with self._persist_lock:
            return self._write_snapshot_locked()

    def _prune_namespace_locked(self, namespace: str) -> None:
        ns_keys = [k for k in self._records if k[0] == namespace]
        overflow = len(ns_keys) - MAX_TRACKED_SOURCES_PER_NAMESPACE
        if overflow <= 0:
            return
        ns_keys.sort(key=lambda k: self._records[k].updated_at)
        for victim in ns_keys[:overflow]:
            self._records.pop(victim, None)

    def cooldown_duration_for_trip(self, consecutive_trips: int) -> float:
        """Return cooldown seconds for the N-th consecutive trip.

        Applies ``1x`` on trips 1-2 (preserving the v1.1.0 half-open 2nd-trip contract)
        and exponential ``2x / 4x`` backoff starting at trip 3, capped at
        ``max_cooldown_multiplier * cooldown_seconds`` (default ``4 * DEFAULT_COOLDOWN_SECONDS``).
        """
        trips = max(1, int(consecutive_trips))
        if trips <= 2:
            mult = 1.0
        else:
            mult = min(self._max_cooldown_multiplier, float(2 ** min(trips - 2, 16)))
        return min(self._max_cooldown_seconds, self._cooldown_seconds * mult)

    def record_outcome(
        self,
        namespace: str,
        source_id: str,
        *,
        ok: bool,
        latency_ms: float,
        status_code: int = 0,
        empty_payload: bool = False,
        error: BaseException | str | None = None,
        connection_refused: bool = False,
    ) -> dict[str, Any]:
        """Record an exchange outcome and update EWMA latency & exponential half-open circuit state."""
        self._ensure_loaded()
        ns = normalize_namespace(namespace, default=self._default_namespace)
        skey = sanitize_source_key(source_id)
        if not skey:
            return {}

        sample_ms = _clamp_float(
            latency_ms,
            self._exploration_ewma_ms,
            low=_MIN_LATENCY_MS,
            high=_MAX_LATENCY_MS,
        )
        code = _clamp_int(status_code, 0, low=0, high=999)
        now = self._now()
        force_save = False

        explicit_refused = bool(connection_refused or _is_explicit_connection_refused(error))
        is_hard_status = code in HARD_FAILURE_STATUS_CODES or code in TIMEOUT_STATUS_CODES
        is_transport_fail = (not ok and not empty_payload) and (
            code <= 0 or _is_hard_transport_error(error) or explicit_refused
        )
        is_hard_failure = (not ok and not empty_payload) and (is_hard_status or is_transport_fail)

        with self._lock:
            first_persist = self._persisted_seq == 0 and self._mutation_seq == 0
            rec = self._records.get((ns, skey))
            if rec is None:
                rec = _SourceRecord(ewma_ms=self._exploration_ewma_ms)
                self._records[(ns, skey)] = rec
                self._prune_namespace_locked(ns)

            was_cooling = rec.is_cooling(now)
            was_half_open = rec.is_half_open(now)

            if ok and not empty_payload:
                if not rec.ewma_initialized:
                    rec.ewma_ms = sample_ms
                    rec.ewma_initialized = True
                else:
                    rec.ewma_ms = (1.0 - self._alpha) * rec.ewma_ms + self._alpha * sample_ms
                rec.ok_count = min(_MAX_COUNTER, rec.ok_count + 1)
                rec.total_count = min(_MAX_COUNTER, rec.total_count + 1)
                if (
                    was_cooling
                    or was_half_open
                    or rec.consecutive_hard_failures > 0
                    or rec.consecutive_trips > 0
                ):
                    force_save = True
                rec.consecutive_hard_failures = 0
                rec.soft_fail_streak = 0
                rec.consecutive_trips = 0
                rec.cooldown_until = 0.0
                rec.last_status = code if code > 0 else 200
                rec.updated_at = now
            elif empty_payload or not is_hard_failure:
                # Soft failure: HTTP 200 24B empty shell / invalid payload, or transient 429/5xx.
                rec.total_count = min(_MAX_COUNTER, rec.total_count + 1)
                rec.soft_fail_count = min(_MAX_COUNTER, rec.soft_fail_count + 1)
                rec.soft_fail_streak = min(10_000, rec.soft_fail_streak + 1)
                if empty_payload:
                    rec.empty_payload_count = min(_MAX_COUNTER, rec.empty_payload_count + 1)
                    if 200 <= code < 300:
                        rec.consecutive_hard_failures = 0
                base_ms = rec.ewma_ms if rec.ewma_initialized else self._exploration_ewma_ms
                penalized_ms = min(_MAX_LATENCY_MS, max(sample_ms, base_ms) * 1.35 + 450.0)
                if not rec.ewma_initialized:
                    rec.ewma_ms = penalized_ms
                    rec.ewma_initialized = True
                else:
                    rec.ewma_ms = (1.0 - self._alpha) * rec.ewma_ms + self._alpha * penalized_ms
                rec.last_status = code if code > 0 else (200 if empty_payload else 0)
                rec.updated_at = now
            else:
                # Hard failure: 403 / 404 / 410 / timeout 408/504/522/524 / transport error / refused.
                rec.total_count = min(_MAX_COUNTER, rec.total_count + 1)
                rec.hard_fail_count = min(_MAX_COUNTER, rec.hard_fail_count + 1)
                rec.consecutive_hard_failures = min(10_000, rec.consecutive_hard_failures + 1)
                base_ms = rec.ewma_ms if rec.ewma_initialized else self._exploration_ewma_ms
                penalized_ms = min(_MAX_LATENCY_MS, max(sample_ms, base_ms) * 1.5 + 800.0)
                if not rec.ewma_initialized:
                    rec.ewma_ms = penalized_ms
                    rec.ewma_initialized = True
                else:
                    rec.ewma_ms = (1.0 - self._alpha) * rec.ewma_ms + self._alpha * penalized_ms
                rec.last_status = code
                rec.updated_at = now

                should_trip = (
                    explicit_refused
                    or was_half_open
                    or was_cooling
                    or rec.consecutive_hard_failures >= self._hard_fail_threshold
                )
                if should_trip:
                    rec.trip_count = min(_MAX_COUNTER, rec.trip_count + 1)
                    rec.consecutive_trips = min(10_000, rec.consecutive_trips + 1)
                    rec.cooldown_until = now + self.cooldown_duration_for_trip(rec.consecutive_trips)
                    force_save = True

            self._mutation_seq += 1
            snapshot = self._format_metrics_locked(rec, now)
            if first_persist:
                force_save = True

        self._maybe_persist(force=force_save)
        return snapshot

    def _lookup_record_locked(self, skey: str, namespace: str | None) -> _SourceRecord | None:
        if namespace is not None:
            ns = normalize_namespace(namespace, default=self._default_namespace)
            return self._records.get((ns, skey))
        direct = self._records.get((self._default_namespace, skey))
        if direct is not None:
            return direct
        best: _SourceRecord | None = None
        for (rec_ns, rec_skey), rec in self._records.items():
            if rec_skey == skey:
                if best is None or rec.updated_at >= best.updated_at:
                    best = rec
        return best

    def _routing_score(self, rec: _SourceRecord | None, now: float, orig_idx: int) -> float:
        if rec is None or rec.total_count <= 0:
            return self._exploration_ewma_ms + orig_idx * 0.5
        fail_ratio = 1.0 - rec.success_rate
        score = rec.ewma_ms
        if rec.ewma_ms >= self._slow_latency_ms:
            score += 500.0 + (rec.ewma_ms - self._slow_latency_ms) * 0.5
        score += fail_ratio * 1500.0
        score += rec.soft_fail_streak * 600.0
        score += rec.consecutive_hard_failures * 900.0
        if rec.is_half_open(now):
            score += 800.0
        return score + orig_idx * 0.01

    def _classify_candidates(
        self,
        candidates: list[str],
        resolved_ns: str | None,
        now: float,
    ) -> tuple[
        list[tuple[float, int, str]],
        list[tuple[float, int, str]],
        list[tuple[float, int, str]],
        list[tuple[float, int, str]],
        list[tuple[tuple[int, int, float, float, int], float, int, str]],
    ]:
        """Single-pass fast-path classification of mirror candidates.

        Key sanitization runs outside ``self._lock`` to keep lock hold time minimal
        under high concurrent search concurrency.
        """
        sanitized = [(idx, sid, sanitize_source_key(sid)) for idx, sid in enumerate(candidates)]
        proven_healthy: list[tuple[float, int, str]] = []
        unexplored: list[tuple[float, int, str]] = []
        slow_healthy: list[tuple[float, int, str]] = []
        degraded_or_half_open: list[tuple[float, int, str]] = []
        cooling: list[tuple[tuple[int, int, float, float, int], float, int, str]] = []

        slow_threshold = self._slow_latency_ms
        default_ns = self._default_namespace

        with self._lock:
            records = self._records
            fallback_latest: dict[str, _SourceRecord] | None = None
            if resolved_ns is None and records:
                fallback_latest = {}
                for (rec_ns, rec_skey), rec_item in records.items():
                    if rec_ns == default_ns:
                        fallback_latest[rec_skey] = rec_item
                    else:
                        prev = fallback_latest.get(rec_skey)
                        if prev is None:
                            fallback_latest[rec_skey] = rec_item
                        elif (default_ns, rec_skey) not in records and rec_item.updated_at >= prev.updated_at:
                            fallback_latest[rec_skey] = rec_item

            for idx, sid, skey in sanitized:
                if not skey:
                    rec = None
                elif resolved_ns is not None:
                    rec = records.get((resolved_ns, skey))
                else:
                    rec = fallback_latest.get(skey) if fallback_latest is not None else None

                if rec is None or rec.total_count <= 0:
                    unexplored.append((self._exploration_ewma_ms + idx * 0.5, idx, sid))
                    continue
                if rec.is_cooling(now):
                    fallback_key = (
                        0 if rec.ok_count > 0 else 1,
                        rec.consecutive_hard_failures,
                        round(rec.ewma_ms * (2.0 - rec.success_rate), 3),
                        rec.cooldown_until,
                        idx,
                    )
                    cooling.append((fallback_key, self._routing_score(rec, now, idx), idx, sid))
                    continue
                score = self._routing_score(rec, now, idx)
                if rec.state_at(now) == "healthy":
                    if rec.ewma_ms >= slow_threshold:
                        slow_healthy.append((score, idx, sid))
                    else:
                        proven_healthy.append((score, idx, sid))
                else:
                    degraded_or_half_open.append((score, idx, sid))

        return proven_healthy, unexplored, slow_healthy, degraded_or_half_open, cooling

    def _resolve_sources_and_namespace(
        self,
        source_ids: Iterable[str] | str,
        _sources: Iterable[str] | None,
        namespace: str | None,
    ) -> tuple[list[str], str | None]:
        if isinstance(source_ids, str):
            if _sources is None:
                raise TypeError("split_waves requires an iterable of source_ids")
            resolved_ns: str | None = normalize_namespace(source_ids, default=self._default_namespace)
            raw_iter = _sources
        else:
            resolved_ns = (
                normalize_namespace(namespace, default=self._default_namespace)
                if namespace is not None
                else None
            )
            raw_iter = source_ids

        deduped: list[str] = []
        seen: set[str] = set()
        for item in raw_iter:
            sid = str(item) if item is not None else ""
            if not sid.strip() or sid in seen:
                continue
            seen.add(sid)
            deduped.append(sid)
        return deduped, resolved_ns

    def split_waves(
        self,
        source_ids: Iterable[str] | str,
        _sources: Iterable[str] | None = None,
        *,
        namespace: str | None = None,
        fast_k: int = 6,
        include_cooling_if_all_tripped: bool = True,
    ) -> tuple[list[str], list[str]]:
        """Split *source_ids* into ``(wave1_fast, wave2_deep)`` without mutating inputs.

        * **Wave-1 (Fast lane)**: up to ``fast_k`` sources combining Top-K lowest-EWMA
          proven fast healthy sources with a gentle exploration quota for unprobed new sources.
        * **Wave-2 (Deep lane)**: remaining non-cooling sources (overflow fast/new, slow-latency
          demoted healthy mirrors, and degraded/half-open recovery probes) ordered by health score.
        * **All-cooling fallback**: when every candidate is inside its active cooldown
          and ``include_cooling_if_all_tripped`` is ``True``, the single best recovery
          candidate is released in Wave-1 to prevent empty results.
        """
        self._ensure_loaded()
        candidates, resolved_ns = self._resolve_sources_and_namespace(source_ids, _sources, namespace)
        if not candidates:
            return [], []

        k = max(0, int(fast_k))
        now = self._now()

        proven_healthy, unexplored, slow_healthy, degraded_or_half_open, cooling = (
            self._classify_candidates(candidates, resolved_ns, now)
        )

        active_total = (
            len(proven_healthy)
            + len(unexplored)
            + len(slow_healthy)
            + len(degraded_or_half_open)
        )
        if active_total == 0:
            if include_cooling_if_all_tripped and cooling and k > 0:
                cooling.sort(key=lambda item: item[0])
                return [cooling[0][3]], []
            return [], []

        proven_healthy.sort(key=lambda item: (item[0], item[1]))
        unexplored.sort(key=lambda item: (item[0], item[1]))
        slow_healthy.sort(key=lambda item: (item[0], item[1]))
        degraded_or_half_open.sort(key=lambda item: (item[0], item[1]))

        if k <= 0:
            healthy_and_new = sorted(proven_healthy + unexplored, key=lambda item: (item[0], item[1]))
            all_active = [
                sid for _score, _idx, sid in healthy_and_new + slow_healthy + degraded_or_half_open
            ]
            return [], all_active

        # Reserve a gentle exploration slice when proven fast sources would otherwise crowd out all new sources,
        # while still letting additional unexplored sources beat sluggish sources naturally by score.
        if proven_healthy and unexplored and k >= 3:
            min_explore = min(len(unexplored), max(1, k // 3))
        elif not proven_healthy and unexplored:
            min_explore = min(len(unexplored), k)
        else:
            min_explore = 0

        reserved_explore = unexplored[:min_explore]
        rem_unexplored = unexplored[min_explore:]

        primary_slots = max(0, k - len(reserved_explore))
        blended_pool = sorted(proven_healthy + rem_unexplored, key=lambda item: (item[0], item[1]))
        selected_primary = blended_pool[:primary_slots]
        overflow_blended = blended_pool[primary_slots:]

        wave1_entries = selected_primary + reserved_explore

        # If Wave-1 still has capacity, fill from slow healthy sources first, then degraded/half-open probes.
        slots_left = k - len(wave1_entries)
        if slots_left > 0 and slow_healthy:
            wave1_entries.extend(slow_healthy[:slots_left])
            rem_slow = slow_healthy[slots_left:]
            slots_left = k - len(wave1_entries)
        else:
            rem_slow = slow_healthy

        if slots_left > 0 and degraded_or_half_open:
            wave1_entries.extend(degraded_or_half_open[:slots_left])
            rem_degraded = degraded_or_half_open[slots_left:]
        else:
            rem_degraded = degraded_or_half_open

        wave1_entries.sort(key=lambda item: (item[0], item[1]))
        wave2_entries = overflow_blended + rem_slow + rem_degraded

        wave1 = [sid for _score, _idx, sid in wave1_entries]
        wave2 = [sid for _score, _idx, sid in wave2_entries]
        return wave1, wave2

    def rank_sources(
        self,
        source_ids: Iterable[str] | str,
        _sources: Iterable[str] | None = None,
        *,
        namespace: str | None = None,
        include_cooling: bool = False,
    ) -> list[str]:
        """Return *source_ids* ordered from healthiest/fastest to slowest in a single pass."""
        self._ensure_loaded()
        candidates, resolved_ns = self._resolve_sources_and_namespace(source_ids, _sources, namespace)
        if not candidates:
            return []

        now = self._now()
        proven_healthy, unexplored, slow_healthy, degraded_or_half_open, cooling = (
            self._classify_candidates(candidates, resolved_ns, now)
        )

        primary = sorted(proven_healthy + unexplored, key=lambda item: (item[0], item[1]))
        slow_healthy.sort(key=lambda item: (item[0], item[1]))
        degraded_or_half_open.sort(key=lambda item: (item[0], item[1]))

        ranked = [sid for _score, _idx, sid in primary + slow_healthy + degraded_or_half_open]
        if not include_cooling or not cooling:
            return ranked

        if not ranked:
            cooling.sort(key=lambda item: item[0])
            best_sid = cooling[0][3]
            rest = sorted(cooling[1:], key=lambda item: (item[1], item[2]))
            return [best_sid] + [sid for _fk, _score, _idx, sid in rest]

        cooling.sort(key=lambda item: (item[1], item[2]))
        return ranked + [sid for _fk, _score, _idx, sid in cooling]

    def filter_active_sources(
        self,
        namespace: str,
        source_ids: Iterable[str],
        *,
        include_cooling_if_all_tripped: bool = True,
    ) -> tuple[list[str], list[str]]:
        """Fast-path split returning ``(active_ranked, bypassed_cooling)`` in one lock pass."""
        self._ensure_loaded()
        candidates, resolved_ns = self._resolve_sources_and_namespace(namespace, source_ids, None)
        if not candidates:
            return [], []

        now = self._now()
        proven_healthy, unexplored, slow_healthy, degraded_or_half_open, cooling = (
            self._classify_candidates(candidates, resolved_ns, now)
        )

        primary = sorted(proven_healthy + unexplored, key=lambda item: (item[0], item[1]))
        slow_healthy.sort(key=lambda item: (item[0], item[1]))
        degraded_or_half_open.sort(key=lambda item: (item[0], item[1]))
        active = [sid for _score, _idx, sid in primary + slow_healthy + degraded_or_half_open]

        if not active and include_cooling_if_all_tripped and cooling:
            cooling.sort(key=lambda item: item[0])
            return [cooling[0][3]], [sid for _fk, _score, _idx, sid in cooling[1:]]

        bypassed = [sid for _fk, _score, _idx, sid in cooling]
        return active, bypassed

    def reset_circuit(
        self,
        namespace: str | None = None,
        source_id: str | None = None,
    ) -> int:
        """Reset circuit cooldown and failure streaks scoped by *namespace* and/or *source_id*."""
        self._ensure_loaded()
        target_ns = normalize_namespace(namespace) if namespace is not None else None
        target_skey = sanitize_source_key(source_id) if source_id is not None else None
        if source_id is not None and not target_skey:
            return 0

        reset_count = 0
        now = self._now()
        with self._lock:
            for (ns, skey), rec in self._records.items():
                if target_ns is not None and ns != target_ns:
                    continue
                if target_skey is not None and skey != target_skey:
                    continue
                if (
                    rec.cooldown_until > 0.0
                    or rec.consecutive_hard_failures > 0
                    or rec.soft_fail_streak > 0
                    or rec.consecutive_trips > 0
                ):
                    rec.cooldown_until = 0.0
                    rec.consecutive_hard_failures = 0
                    rec.soft_fail_streak = 0
                    rec.consecutive_trips = 0
                    rec.updated_at = now
                    reset_count += 1
            if reset_count > 0:
                self._mutation_seq += 1

        if reset_count > 0:
            self._maybe_persist(force=True)
        return reset_count

    def _format_metrics_locked(self, rec: _SourceRecord, now: float) -> dict[str, Any]:
        state = rec.state_at(now)
        rem = max(0.0, rec.cooldown_until - now) if state == "cooling" else 0.0
        mult = (
            round(self.cooldown_duration_for_trip(rec.consecutive_trips) / self._cooldown_seconds, 2)
            if rec.consecutive_trips > 0
            else 1.0
        )
        return {
            "ewma_ms": round(rec.ewma_ms, 2),
            "success_rate": round(rec.success_rate, 4),
            "ok_count": rec.ok_count,
            "total_count": rec.total_count,
            "hard_fail_count": rec.hard_fail_count,
            "soft_fail_count": rec.soft_fail_count,
            "empty_payload_count": rec.empty_payload_count,
            "consecutive_hard_failures": rec.consecutive_hard_failures,
            "soft_fail_streak": rec.soft_fail_streak,
            "last_status": rec.last_status,
            "cooldown_until": rec.cooldown_until,
            "cooldown_remaining_s": round(rem, 3),
            "trip_count": rec.trip_count,
            "consecutive_trips": rec.consecutive_trips,
            "cooldown_multiplier": mult,
            "slow": bool(rec.total_count > 0 and rec.ewma_ms >= self._slow_latency_ms),
            "state": state,
        }

    def get_source_metrics(self, namespace: str, source_id: str) -> dict[str, Any] | None:
        """Return a snapshot dict for ``(namespace, source_id)`` or ``None`` if unseen."""
        self._ensure_loaded()
        ns = normalize_namespace(namespace, default=self._default_namespace)
        skey = sanitize_source_key(source_id)
        if not skey:
            return None
        now = self._now()
        with self._lock:
            rec = self._records.get((ns, skey))
            if rec is None:
                return None
            return self._format_metrics_locked(rec, now)

    def circuit_state(self, namespace: str, source_id: str) -> str:
        """Return ``'unseen'``, ``'healthy'``, ``'degraded'``, ``'cooling'``, or ``'half_open'``."""
        self._ensure_loaded()
        ns = normalize_namespace(namespace, default=self._default_namespace)
        skey = sanitize_source_key(source_id)
        if not skey:
            return "unseen"
        now = self._now()
        with self._lock:
            rec = self._records.get((ns, skey))
            if rec is None:
                return "unseen"
            return rec.state_at(now)

    def is_cooling(self, namespace: str, source_id: str) -> bool:
        self._ensure_loaded()
        ns = normalize_namespace(namespace, default=self._default_namespace)
        skey = sanitize_source_key(source_id)
        if not skey:
            return False
        now = self._now()
        with self._lock:
            rec = self._records.get((ns, skey))
            return bool(rec is not None and rec.is_cooling(now))

    def should_bypass(self, namespace: str, source_id: str) -> bool:
        """Fast-path O(1) check returning ``True`` when a cooling source should be bypassed immediately."""
        return self.is_cooling(namespace, source_id)

    def is_half_open(self, namespace: str, source_id: str) -> bool:
        self._ensure_loaded()
        ns = normalize_namespace(namespace, default=self._default_namespace)
        skey = sanitize_source_key(source_id)
        if not skey:
            return False
        now = self._now()
        with self._lock:
            rec = self._records.get((ns, skey))
            return bool(rec is not None and rec.is_half_open(now))

    def get_ewma_ms(self, namespace: str, source_id: str) -> float:
        """Return tracked EWMA latency in milliseconds, or ``0.0`` if unseen."""
        self._ensure_loaded()
        ns = normalize_namespace(namespace, default=self._default_namespace)
        skey = sanitize_source_key(source_id)
        if not skey:
            return 0.0
        with self._lock:
            rec = self._records.get((ns, skey))
            if rec is None or rec.total_count <= 0:
                return 0.0
            return float(rec.ewma_ms)

    def score_source(self, namespace: str, source_id: str) -> float:
        """Return fast-path mirror routing score (lower is better; ``math.inf`` when cooling)."""
        self._ensure_loaded()
        ns = normalize_namespace(namespace, default=self._default_namespace)
        skey = sanitize_source_key(source_id)
        if not skey:
            return self._exploration_ewma_ms
        now = self._now()
        with self._lock:
            rec = self._records.get((ns, skey))
            if rec is None or rec.total_count <= 0:
                return self._exploration_ewma_ms
            if rec.is_cooling(now):
                return math.inf
            return self._routing_score(rec, now, 0)

    def snapshot_summary(self, namespace: str | None = None) -> dict[str, Any]:
        """Return a thread-safe structured telemetry summary across workspaces."""
        self._ensure_loaded()
        filter_ns = normalize_namespace(namespace) if namespace is not None else None
        now = self._now()

        namespaces_out: dict[str, dict[str, Any]] = {}
        totals = {"healthy": 0, "degraded": 0, "cooling": 0, "half_open": 0}
        total_sources = 0

        with self._lock:
            items = sorted(self._records.items())
            for (ns, skey), rec in items:
                if filter_ns is not None and ns != filter_ns:
                    continue
                info = self._format_metrics_locked(rec, now)
                state = info["state"]
                ns_bucket = namespaces_out.setdefault(
                    ns,
                    {
                        "total": 0,
                        "healthy": 0,
                        "degraded": 0,
                        "cooling": 0,
                        "half_open": 0,
                        "sources": {},
                    },
                )
                ns_bucket["total"] += 1
                ns_bucket[state] = ns_bucket.get(state, 0) + 1
                ns_bucket["sources"][skey] = info
                totals[state] = totals.get(state, 0) + 1
                total_sources += 1

        return {
            "version": TELEMETRY_SCHEMA_VERSION,
            "generated_at": round(now, 3),
            "total_sources": total_sources,
            "healthy_sources": totals["healthy"],
            "degraded_sources": totals["degraded"],
            "cooling_sources": totals["cooling"],
            "half_open_sources": totals["half_open"],
            "namespaces": namespaces_out,
        }


_SHARED_ROUTER_LOCK = threading.Lock()
_SHARED_ROUTER: SourceHealthRouter | None = None
_SHARED_ROUTER_DIR: Path | None = None


def shared_source_router() -> SourceHealthRouter:
    """Return the process-wide :class:`SourceHealthRouter` bound to ``app_dir()``."""
    global _SHARED_ROUTER, _SHARED_ROUTER_DIR
    current_dir = app_dir()
    with _SHARED_ROUTER_LOCK:
        if _SHARED_ROUTER is None or _SHARED_ROUTER_DIR != current_dir:
            _SHARED_ROUTER = SourceHealthRouter()
            _SHARED_ROUTER_DIR = current_dir
        return _SHARED_ROUTER


def reset_shared_source_router() -> None:
    """Clear the cached process-wide singleton (for isolated test fixtures)."""
    global _SHARED_ROUTER, _SHARED_ROUTER_DIR
    with _SHARED_ROUTER_LOCK:
        _SHARED_ROUTER = None
        _SHARED_ROUTER_DIR = None


__all__ = [
    "CLOCK_EPSILON",
    "DEFAULT_COOLDOWN_SECONDS",
    "DEFAULT_EMPTY_SHELL_MAX_BYTES",
    "DEFAULT_EWMA_ALPHA",
    "DEFAULT_EXPLORATION_EWMA_MS",
    "DEFAULT_HARD_FAIL_THRESHOLD",
    "DEFAULT_MAX_COOLDOWN_MULTIPLIER",
    "DEFAULT_SAVE_INTERVAL_S",
    "DEFAULT_SLOW_LATENCY_MS",
    "HARD_FAILURE_STATUS_CODES",
    "TELEMETRY_FILENAME",
    "TIMEOUT_STATUS_CODES",
    "WORKSPACE_NAMESPACES",
    "SourceHealthRouter",
    "is_empty_shell_payload",
    "normalize_namespace",
    "reset_shared_source_router",
    "sanitize_source_key",
    "shared_source_router",
]
