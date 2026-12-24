"""Netdisk source health tracker (30-min circuit breaker), title hit grouping, and remote feed sync."""
from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
import ipaddress
import json
import logging
import math
from pathlib import Path
import re
import socket
import threading
import time
from typing import Callable, Iterable
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit

import requests

from .netdisk_search_models import (
    LOGIN_FREE_PLATFORMS,
    MAX_NETDISK_SOURCES,
    NetdiskHit,
    NetdiskSource,
    normalize_platform,
    rank_netdisk_hits,
)
from .durable import atomic_write_text
from .settings import app_dir

_log = logging.getLogger(__name__)

NETDISK_HEALTH_FILE = "netdisk_source_health.json"
DEFAULT_ND_FAIL_THRESHOLD = 3
DEFAULT_ND_COOLDOWN_SECS = 30 * 60
DEAD_SOURCE_COOLDOWN_SECS = 15 * 60

_DEAD_SOURCE_ERROR_RE = re.compile(
    r"(?:connectionerror|connectionrefused|connecttimeout|newconnectionerror|nameresolutionerror|"
    r"max\s+retries\s+exceeded|failed\s+to\s+establish\s+a\s+new\s+connection|remotedisconnected|"
    r"connection\s+aborted|sslerror|certificate_verify_failed|"
    r"\bhttp\s+(?:401|403|404|410)\b|rest_disabled|rest_forbidden|rest_cannot_access|"
    r"拒绝连接|无法连接)",
    re.I,
)


def is_dead_source_error(error: object) -> bool:
    """Return True when *error* indicates an unreachable/refused/403/404 dead endpoint warranting immediate cooldown."""
    txt = str(error or "").strip()
    if not txt:
        return False
    # Exclude pure read-timeout / per-source wall-timeout strings so transient slow sources still use fail_threshold.
    low = txt.lower()
    if ("read timed out" in low or "单源检索超时" in txt) and "connecttimeout" not in low and "max retries" not in low:
        return False
    return bool(_DEAD_SOURCE_ERROR_RE.search(txt))

# The persisted metrics are defensive input: the file can be hand-edited or half-written by an older build, so every
# field is clamped to a sane range instead of letting float()/int() raise later on the GUI thread.
_MAX_HEALTH_COUNT = 1_000_000_000
_MAX_HEALTH_MS = 3_600_000.0
_MAX_HEALTH_TS = 100_000_000_000.0
_HEALTH_INT_FIELDS = ("ok", "fail", "streak", "verified_hits", "expired_hits", "healed_pwd_hits")
_HEALTH_FLOAT_FIELDS = ("cool_until", "avg_ms", "last_ok", "last_fail")


def _safe_float(value: object, default: float = 0.0) -> float:
    """Coerce one persisted value to a finite float; an invalid type/value becomes *default*, never raises."""
    if isinstance(value, bool):
        return default
    try:
        num = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return default
    return num if math.isfinite(num) else default


def _safe_int(value: object, default: int = 0) -> int:
    """Coerce one persisted value to an int; an invalid type/value becomes *default*, never raises."""
    if isinstance(value, bool):
        return default
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return default


def _clamped_count(value: object) -> int:
    return min(_MAX_HEALTH_COUNT, max(0, _safe_int(value)))


def _clamped_ts(value: object) -> float:
    return min(_MAX_HEALTH_TS, max(0.0, _safe_float(value)))


def _clamped_ms(value: object) -> float:
    return min(_MAX_HEALTH_MS, max(0.0, _safe_float(value)))


def _sanitize_health_entry(raw: object) -> dict | None:
    """Normalise one per-source record from disk; a non-dict record is dropped, bad fields are zeroed."""
    if not isinstance(raw, dict):
        return None
    cur: dict = {}
    for key, value in raw.items():
        if key in _HEALTH_INT_FIELDS:
            cur[key] = _clamped_count(value)
        elif key == "avg_ms":
            cur[key] = _clamped_ms(value)
        elif key in _HEALTH_FLOAT_FIELDS:
            cur[key] = _clamped_ts(value)
        elif key == "last_error":
            cur[key] = ("" if value is None else str(value))[:160]
        elif isinstance(value, float) and not math.isfinite(value):
            continue  # drop unknown-field NaN/Infinity so a later save stays plain JSON
        else:
            cur[key] = value  # keep unknown fields for forward compatibility
    return cur


class NetdiskSourceHealth:
    """Tracks per-source success rate, avg latency, and 30-minute automatic cooldown."""

    def __init__(
        self,
        base_dir: Path | None = None,
        *,
        fail_threshold: int = DEFAULT_ND_FAIL_THRESHOLD,
        cooldown_seconds: float = DEFAULT_ND_COOLDOWN_SECS,
    ):
        self._dir = Path(base_dir) if base_dir is not None else app_dir()
        self._threshold = max(1, int(fail_threshold))
        self._cooldown = max(60.0, float(cooldown_seconds))
        # Serialises every read/write of self._data and the health file: up to six search workers record results while
        # the GUI thread reads source_scores()/summary_text(); an unlocked dict iteration could raise RuntimeError and
        # two writers could truncate the same temp file.
        self._lock = threading.RLock()
        self._data: dict[str, dict] = self._load()

    @property
    def path(self) -> Path:
        return self._dir / NETDISK_HEALTH_FILE

    def _load(self) -> dict[str, dict]:
        if not self.path.is_file():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError) as exc:
            _log.debug("netdisk_health: failed to load %s: %s", self.path, exc)
            return {}
        if not isinstance(raw, dict):
            return {}
        data: dict[str, dict] = {}
        for source_id, entry in raw.items():
            clean = _sanitize_health_entry(entry)
            if clean is not None:
                data[str(source_id)] = clean
        return data

    def save(self) -> bool:
        """Persist the metrics atomically; a disk failure is reported as False, never raised at the GUI thread."""
        with self._lock:
            try:
                payload = json.dumps(self._data, ensure_ascii=False, indent=2)
            except (TypeError, ValueError):
                return False
            try:
                atomic_write_text(self.path, payload)
            except OSError:
                return False
        return True

    def record_ok(self, source_id: str, latency_ms: int = 0, *, now: float | None = None) -> None:
        ts = time.time() if now is None else float(now)
        with self._lock:
            cur = dict(self._data.get(source_id) or {})
            ok_n = _clamped_count(cur.get("ok")) + 1
            prev_avg = _clamped_ms(cur.get("avg_ms"))
            latency = _clamped_ms(latency_ms)
            avg_ms = latency if prev_avg <= 0 else (prev_avg * 0.7 + latency * 0.3)
            cur.update({"ok": ok_n, "streak": 0, "cool_until": 0.0, "avg_ms": round(avg_ms, 1), "last_ok": ts, "last_error": ""})
            self._data[source_id] = cur
            self.save()

    def record_error(self, source_id: str, error: str = "", *, now: float | None = None) -> bool:
        ts = time.time() if now is None else float(now)
        err_str = str(error or "")[:160]
        fast_dead = is_dead_source_error(err_str)
        with self._lock:
            cur = dict(self._data.get(source_id) or {})
            fail_n = _clamped_count(cur.get("fail")) + 1
            streak = _clamped_count(cur.get("streak")) + 1
            tripped = fast_dead or (streak >= self._threshold)
            cur.update({"fail": fail_n, "streak": streak, "last_fail": ts, "last_error": err_str})
            if tripped:
                cd = (
                    DEAD_SOURCE_COOLDOWN_SECS
                    if (fast_dead and self._cooldown == DEFAULT_ND_COOLDOWN_SECS)
                    else self._cooldown
                )
                cur["cool_until"] = max(_clamped_ts(cur.get("cool_until")), ts + cd)
            self._data[source_id] = cur
            self.save()
        return tripped

    def is_cooled_down(self, source_id: str, *, now: float | None = None) -> bool:
        ts = time.time() if now is None else float(now)
        with self._lock:
            cur = self._data.get(source_id)
            if not isinstance(cur, dict):
                return False
            return _clamped_ts(cur.get("cool_until")) > ts

    def reset_source(self, source_id: str) -> None:
        with self._lock:
            if source_id in self._data:
                self._data.pop(source_id, None)
                self.save()

    def filter_active(
        self,
        sources: Iterable[NetdiskSource],
        *,
        now: float | None = None,
    ) -> tuple[tuple[NetdiskSource, ...], int]:
        out: list[NetdiskSource] = []
        skipped = 0
        for s in sources:
            if s.enabled and self.is_cooled_down(s.id, now=now):
                out.append(replace(s, enabled=False))
                skipped += 1
            else:
                out.append(s)
        return tuple(out), skipped

    def record_probe_results(self, hits: Iterable[NetdiskHit]) -> None:
        """Aggregate verified/expired share counts per source so polluted dead-link sources sink in ranking."""
        per_src: dict[str, list[int]] = {}
        for h in hits:
            sid = (h.source_id or "").strip()
            if not sid:
                continue
            val = getattr(h, "validity", "")
            if val not in ("valid", "expired") and getattr(h, "availability_tier", "") != "L4":
                continue
            bucket = per_src.setdefault(sid, [0, 0, 0])
            bucket[0] += 1
            if val == "expired" or getattr(h, "availability_tier", "") == "L4":
                bucket[1] += 1
            if "自动纠偏提取码" in str(getattr(h, "validity_reason", "") or ""):
                bucket[2] += 1
        if not per_src:
            return
        with self._lock:
            for sid, (ver_n, exp_n, pwd_n) in per_src.items():
                cur = dict(self._data.get(sid) or {})
                cur["verified_hits"] = _clamped_count(cur.get("verified_hits")) + ver_n
                cur["expired_hits"] = _clamped_count(cur.get("expired_hits")) + exp_n
                cur["healed_pwd_hits"] = _clamped_count(cur.get("healed_pwd_hits")) + pwd_n
                self._data[sid] = cur
            self.save()

    def source_scores(self) -> dict[str, float]:
        """Compute continuous quality scores [-4.0 .. +2.0] combining response rate and live dead-share rate."""
        scores: dict[str, float] = {}
        with self._lock:
            items = list(self._data.items())  # snapshot: no 'dictionary changed size during iteration'
        for sid, cur in items:
            if not isinstance(cur, dict):
                continue
            ok_n = _clamped_count(cur.get("ok"))
            fail_n = _clamped_count(cur.get("fail"))
            ok_rate = (ok_n / max(1, ok_n + fail_n)) if (ok_n + fail_n) > 0 else 0.7
            ver_n = _clamped_count(cur.get("verified_hits"))
            exp_n = _clamped_count(cur.get("expired_hits"))
            dead_rate = (exp_n / ver_n) if ver_n >= 3 else 0.0
            scores[sid] = round(ok_rate * 2.0 - dead_rate * 4.0, 3)
        return scores

    def summary_text(self, source_id: str, *, now: float | None = None) -> str:
        ts = time.time() if now is None else float(now)
        with self._lock:
            cur = self._data.get(source_id)
            if not isinstance(cur, dict):
                return "未统计"
            cool_until = _clamped_ts(cur.get("cool_until"))
            if cool_until > ts:
                rem_min = max(1, int((cool_until - ts + 59) // 60))
                return f"熔断冷却中（剩余 {rem_min} 分钟）"
            ok_n = _clamped_count(cur.get("ok"))
            fail_n = _clamped_count(cur.get("fail"))
            total = ok_n + fail_n
            ver_n = _clamped_count(cur.get("verified_hits"))
            exp_n = _clamped_count(cur.get("expired_hits"))
            dead_part = f" · 死链率 {int(round((exp_n / ver_n) * 100))}%" if ver_n >= 3 else ""
            if total <= 0:
                return f"未统计{dead_part}" if dead_part else "未统计"
            rate = int(round((ok_n / total) * 100))
            avg_ms = int(round(_clamped_ms(cur.get("avg_ms"))))
            base = f"成功率 {rate}% · 均值 {avg_ms} ms" if avg_ms > 0 else f"成功率 {rate}%"
            return base + dead_part

    def circuit_status(self, source_id: str, *, now: float | None = None) -> str:
        """Return coarse health status ('healthy' | 'degraded' | 'open_circuit') from tracked metrics."""
        ts = time.time() if now is None else float(now)
        with self._lock:
            cur = self._data.get(source_id)
            if not isinstance(cur, dict):
                return "healthy"
            if _clamped_ts(cur.get("cool_until")) > ts:
                return "open_circuit"
            if _clamped_count(cur.get("streak")) > 0:
                return "degraded"
            return "healthy"


_TIMEOUT_ERROR_RE = re.compile(r"timeout|timed\s*out|超时|read\s*error|connection\s*reset", re.I)


@dataclass
class _CircuitEntry:
    consecutive_failures: int = 0
    open_until: float = 0.0
    half_open_probes: int = 0
    success_count: int = 0
    failure_count: int = 0
    timeout_count: int = 0
    trip_count: int = 0
    last_error: str = ""
    last_ok_at: float = 0.0
    last_failure_at: float = 0.0


class NetdiskSourceCircuitBreaker:
    """Thread-safe per-source circuit breaker with cooldown, half-open recovery, and manual retry bypass."""

    def __init__(
        self,
        *,
        fail_threshold: int = DEFAULT_ND_FAIL_THRESHOLD,
        cooldown_seconds: float = DEFAULT_ND_COOLDOWN_SECS,
        half_open_max_probes: int = 1,
        health: NetdiskSourceHealth | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._fail_threshold = max(1, int(fail_threshold))
        self._cooldown = max(0.0, float(cooldown_seconds))
        self._half_open_max_probes = max(1, int(half_open_max_probes))
        self._health = health
        self._clock = clock or time.time
        self._lock = threading.RLock()
        self._entries: dict[str, _CircuitEntry] = {}

    def _now(self, now: float | None = None) -> float:
        return float(self._clock() if now is None else now)

    def _status_for(self, entry: _CircuitEntry | None, ts: float) -> str:
        if entry is None:
            return "healthy"
        if entry.open_until > 0.0:
            if ts < entry.open_until:
                return "open_circuit"
            return "degraded"
        if entry.consecutive_failures > 0:
            return "degraded"
        return "healthy"

    def status(self, source_id: str, *, now: float | None = None) -> str:
        """Return 'healthy', 'degraded', or 'open_circuit' for *source_id*."""
        ts = self._now(now)
        with self._lock:
            return self._status_for(self._entries.get(source_id), ts)

    def is_open(self, source_id: str, *, now: float | None = None) -> bool:
        return self.status(source_id, now=now) == "open_circuit"

    def is_half_open(self, source_id: str, *, now: float | None = None) -> bool:
        ts = self._now(now)
        with self._lock:
            entry = self._entries.get(source_id)
            return bool(entry is not None and entry.open_until > 0.0 and ts >= entry.open_until)

    def allow_request(
        self,
        source_id: str,
        *,
        explicit_retry: bool = False,
        now: float | None = None,
    ) -> bool:
        """Check whether *source_id* may execute; explicit single-source user retries are never blocked."""
        if explicit_retry:
            return True
        ts = self._now(now)
        with self._lock:
            entry = self._entries.get(source_id)
            if entry is None or entry.open_until <= 0.0:
                return True
            if ts < entry.open_until:
                return False
            return entry.half_open_probes < self._half_open_max_probes

    def try_acquire(
        self,
        source_id: str,
        *,
        explicit_retry: bool = False,
        now: float | None = None,
    ) -> bool:
        """Reserve an execution slot (capping concurrent half-open probes unless *explicit_retry*)."""
        if explicit_retry:
            return True
        ts = self._now(now)
        with self._lock:
            entry = self._entries.get(source_id)
            if entry is None or entry.open_until <= 0.0:
                return True
            if ts < entry.open_until:
                return False
            if entry.half_open_probes >= self._half_open_max_probes:
                return False
            entry.half_open_probes += 1
            return True

    def release_probe(self, source_id: str) -> None:
        """Release a reserved half-open probe slot without counting a failure (e.g. cancelled)."""
        with self._lock:
            entry = self._entries.get(source_id)
            if entry is not None and entry.half_open_probes > 0:
                entry.half_open_probes -= 1

    def record_success(
        self,
        source_id: str,
        latency_ms: int = 0,
        *,
        now: float | None = None,
    ) -> str:
        """Record a healthy response, clearing degradation/open circuit and returning 'healthy'."""
        ts = self._now(now)
        with self._lock:
            entry = self._entries.setdefault(source_id, _CircuitEntry())
            entry.consecutive_failures = 0
            entry.open_until = 0.0
            entry.half_open_probes = 0
            entry.success_count += 1
            entry.last_error = ""
            entry.last_ok_at = ts
        if self._health is not None:
            self._health.record_ok(source_id, latency_ms, now=ts)
        return "healthy"

    def record_failure(
        self,
        source_id: str,
        error: str = "",
        *,
        is_timeout: bool = False,
        now: float | None = None,
    ) -> str:
        """Record a failure/timeout and return updated circuit state (immediate 15-min trip on dead/403/404 sources)."""
        ts = self._now(now)
        err_txt = str(error or "")[:160]
        fast_dead = is_dead_source_error(err_txt)
        timeout_hit = bool(is_timeout or (err_txt and _TIMEOUT_ERROR_RE.search(err_txt)))
        with self._lock:
            entry = self._entries.setdefault(source_id, _CircuitEntry())
            was_half_open = entry.open_until > 0.0 and ts >= entry.open_until
            was_open = entry.open_until > ts
            entry.half_open_probes = max(0, entry.half_open_probes - 1)
            entry.consecutive_failures += 1
            entry.failure_count += 1
            if timeout_hit:
                entry.timeout_count += 1
            entry.last_error = err_txt
            entry.last_failure_at = ts
            if fast_dead or was_half_open or was_open or entry.consecutive_failures >= self._fail_threshold:
                cd = (
                    DEAD_SOURCE_COOLDOWN_SECS
                    if (fast_dead and self._cooldown == DEFAULT_ND_COOLDOWN_SECS)
                    else self._cooldown
                )
                entry.open_until = ts + cd
                entry.trip_count += 1
            new_status = self._status_for(entry, ts)
        if self._health is not None:
            self._health.record_error(source_id, err_txt, now=ts)
        return new_status

    def reset(self, source_id: str | None = None) -> None:
        with self._lock:
            if source_id is None:
                self._entries.clear()
            else:
                self._entries.pop(source_id, None)
        if self._health is not None and source_id is not None:
            self._health.reset_source(source_id)

    def snapshot(self, source_id: str, *, now: float | None = None) -> dict:
        """Export structured circuit status for Studio UI inspection."""
        ts = self._now(now)
        with self._lock:
            entry = self._entries.get(source_id)
            st = self._status_for(entry, ts)
            if entry is None:
                return {
                    "source_id": source_id,
                    "status": st,
                    "half_open": False,
                    "consecutive_failures": 0,
                    "fail_threshold": self._fail_threshold,
                    "success_count": 0,
                    "failure_count": 0,
                    "timeout_count": 0,
                    "trip_count": 0,
                    "cooldown_remaining_s": 0.0,
                    "last_error": "",
                }
            half_open = entry.open_until > 0.0 and ts >= entry.open_until
            rem = max(0.0, round(entry.open_until - ts, 2)) if entry.open_until > ts else 0.0
            return {
                "source_id": source_id,
                "status": st,
                "half_open": half_open,
                "consecutive_failures": entry.consecutive_failures,
                "fail_threshold": self._fail_threshold,
                "success_count": entry.success_count,
                "failure_count": entry.failure_count,
                "timeout_count": entry.timeout_count,
                "trip_count": entry.trip_count,
                "cooldown_remaining_s": rem,
                "last_error": entry.last_error,
            }

    def export_status(
        self,
        source_ids: Iterable[str] | None = None,
        *,
        now: float | None = None,
    ) -> dict[str, dict]:
        """Export per-source status snapshots keyed by source ID."""
        ts = self._now(now)
        with self._lock:
            keys = list(dict.fromkeys(source_ids)) if source_ids is not None else sorted(self._entries.keys())
            return {sid: self.snapshot(sid, now=ts) for sid in keys}

    def status_map(
        self,
        source_ids: Iterable[str] | None = None,
        *,
        now: float | None = None,
    ) -> dict[str, str]:
        """Export compact {source_id: 'healthy'|'degraded'|'open_circuit'} mapping."""
        ts = self._now(now)
        with self._lock:
            keys = list(dict.fromkeys(source_ids)) if source_ids is not None else sorted(self._entries.keys())
            return {sid: self.status(sid, now=ts) for sid in keys}


_GROUP_NOISE_RE = re.compile(r"[\[\]【】()（）《》<>·•\-_|/:：,，。!！?？\s]+")


def _normalize_group_title(title: str) -> str:
    raw = str(title or "").strip().lower()
    if not raw:
        return ""
    cleaned = _GROUP_NOISE_RE.sub("", raw)
    return cleaned[:24] if len(cleaned) >= 4 else raw[:24]


@dataclass(frozen=True)
class NetdiskHitGroup:
    key: str
    title: str
    hits: tuple[NetdiskHit, ...]

    @property
    def has_login_free(self) -> bool:
        return any(h.platform in LOGIN_FREE_PLATFORMS for h in self.hits)

    @property
    def platforms(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(h.platform for h in self.hits))

    @property
    def best_hit(self) -> NetdiskHit:
        return self.hits[0]


def group_netdisk_hits(hits: Iterable[NetdiskHit]) -> tuple[NetdiskHitGroup, ...]:
    """Collapse duplicate-title mirrors across platforms into grouped cards (login-free first)."""
    ranked = rank_netdisk_hits(hits)
    buckets: dict[str, list[NetdiskHit]] = {}
    order: list[str] = []
    for h in ranked:
        gk = _normalize_group_title(h.title) or h.key
        if gk not in buckets:
            buckets[gk] = []
            order.append(gk)
        buckets[gk].append(h)
    groups: list[NetdiskHitGroup] = []
    for gk in order:
        items = tuple(rank_netdisk_hits(buckets[gk]))
        # Choose the clearest title in the group
        best_title = max((x.title for x in items), key=lambda t: (len(t) <= 48, len(t)))
        groups.append(NetdiskHitGroup(key=gk, title=best_title, hits=items))
    groups.sort(key=lambda g: (0 if g.has_login_free else 1, -len(g.platforms)))
    return tuple(groups)


def select_fallback_mirror(failed_hit: NetdiskHit, all_hits: Iterable[NetdiskHit]) -> NetdiskHit | None:
    """Self-healing intra-group failover: return the healthiest non-expired mirror sharing the same title group."""
    target_gk = _normalize_group_title(failed_hit.title)
    candidates: list[NetdiskHit] = []
    for h in all_hits:
        if h.key == failed_hit.key:
            continue
        if h.validity == "expired" or h.availability_tier == "L4":
            continue
        if target_gk and _normalize_group_title(h.title) == target_gk:
            candidates.append(h)
    if not candidates:
        return None
    return rank_netdisk_hits(candidates)[0]


def sync_remote_netdisk_feed(
    feed_url: str,
    existing: Iterable[NetdiskSource],
    *,
    proxy: str | None = None,
    timeout: float = 10.0,
    fetcher: Callable | None = None,
) -> tuple[tuple[NetdiskSource, ...], int]:
    """Fetch a remote JSON source list and merge validated public netdisk sources into ``existing``."""
    from .netdisk_search_adapters import _http_fetch, _is_private_or_loopback_host

    url = str(feed_url or "").strip()
    if not url.startswith(("http://", "https://")) or _is_private_or_loopback_host(url):
        raise ValueError("订阅源地址必须是公开的 HTTP(S) JSON 链接")
    fn = fetcher or _http_fetch
    status, text, _ = fn(url, method="GET", headers={"Accept": "application/json"}, proxy=proxy, timeout=timeout, allow_private=False)
    if status >= 400:
        raise RuntimeError(f"订阅源返回 HTTP {status}")
    raw = json.loads(text)
    rows = raw.get("sources") if isinstance(raw, dict) else raw
    if not isinstance(rows, list):
        raise ValueError("远程订阅 JSON 必须包含 sources 数组")

    merged = list(existing)
    seen_ids = {s.id for s in merged}
    added = 0
    for row in rows:
        try:
            src = NetdiskSource.from_dict(row)
        except (ValueError, TypeError):
            continue
        if src.endpoint and _is_private_or_loopback_host(src.endpoint):
            continue
        if src.id in seen_ids:
            continue
        seen_ids.add(src.id)
        merged.append(src)
        added += 1
        if len(merged) >= MAX_NETDISK_SOURCES:
            break
    return tuple(merged), added


# ---------------------------------------------------------------------------
# Bounded, Polite, LRU-Cached, SSRF-Validated Share-Link Validity Precheck
# ---------------------------------------------------------------------------
SHARE_LINK_STATUS_VALID = "valid"
SHARE_LINK_STATUS_VALID_WITH_PWD = "valid_with_pwd"
SHARE_LINK_STATUS_EXPIRED = "expired"
SHARE_LINK_STATUS_UNKNOWN = "unknown"

SHARE_LINK_STATUS_LABELS: dict[str, str] = {
    SHARE_LINK_STATUS_VALID: "有效",
    SHARE_LINK_STATUS_VALID_WITH_PWD: "含提取码",
    SHARE_LINK_STATUS_EXPIRED: "已失效",
    SHARE_LINK_STATUS_UNKNOWN: "待验",
}

PRECHECK_MAX_CACHE_ENTRIES = 512
PRECHECK_MAX_BODY_BYTES = 32768
PRECHECK_MAX_REDIRECTS = 3
PRECHECK_DEFAULT_POLITE_INTERVAL_S = 0.25
PRECHECK_VALID_TTL_S = 1800.0
PRECHECK_EXPIRED_TTL_S = 3600.0
PRECHECK_UNKNOWN_TTL_S = 60.0

_PRECHECK_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)

_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_BENCHMARK_NET = ipaddress.ip_network("198.18.0.0/15")
_NAT64_NET = ipaddress.ip_network("64:ff9b::/96")

_PRECHECK_PLATFORM_HOST_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("baidu", re.compile(r"(?:^|\.)(?:pan|yun)\.baidu\.com$", re.I)),
    ("quark", re.compile(r"(?:^|\.)pan\.quark\.cn$", re.I)),
    ("aliyun", re.compile(r"(?:^|\.)(?:alipan|aliyundrive)\.com$", re.I)),
    ("uc", re.compile(r"(?:^|\.)(?:drive|fast)\.uc\.cn$", re.I)),
    ("cloud189", re.compile(r"(?:^|\.)cloud\.189\.cn$", re.I)),
    ("115", re.compile(r"(?:^|\.)(?:115|115cdn|anxia)\.com$", re.I)),
)

_PRECHECK_PLATFORM_ALIASES: dict[str, str] = {
    "baidu": "baidu",
    "bd": "baidu",
    "quark": "quark",
    "aliyun": "aliyun",
    "alipan": "aliyun",
    "aliyundrive": "aliyun",
    "uc": "uc",
    "cloud189": "cloud189",
    "tianyi": "cloud189",
    "189": "cloud189",
    "115": "115",
    "115pan": "115",
    "115cdn": "115",
    "anxia": "115",
}

_PRECHECK_EXPIRED_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"来晚[了啦][，,]?\s*(?:你来晚[了啦][，,]?\s*)?(?:该)?分享(?:文件)?已被?取消"
        r"|该分享已(?:失效|过期|取消)|分享链接已(?:失效|过期)|分享的文件已经被取消|分享已(?:取消|失效|过期)"
        r"|该文件已被取消分享|已被取消或不存在|访问链接已失效|内容已取消|此链接已失效|链接已过期",
        re.I,
    ),
    re.compile(
        r"啊哦[，,]?\s*你所访问的页面不存在|文件取消分享了|文件不存在或已删除"
        r"|此链接分享内容可能因为涉及侵权|已被删除或取消分享|分享链接不存在|该分享不存在|提取的文件不存在|资源不存在",
        re.I,
    ),
    re.compile(
        r"share[_\s-]*nofound|share[_\s-]*(?:expired|cancelled?|not[_\s]*found|deleted)"
        r"|ShareLink\.(?:Expired|Cancelled|Forbidden|NotFound)"
        r"|ShareNotFound|ShareExpiredError|ShareAuditNotPass|FileNotFound"
        r"|already\s+expired|has\s+been\s+deleted|was\s+deleted"
        r"|\"(?:errno|code)\"\s*:\s*(?:-9|105|116|117|41004|41008|41010|41011|41020|4100009|4100010|4100012|4100018|4100024)(?![0-9])"
        r"|\"share_state\"\s*:\s*0(?![0-9])|\"(?:is_)?deleted\"\s*:\s*(?:true|1)(?![0-9])",
        re.I,
    ),
)

_PRECHECK_CHALLENGE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"captcha|cloudflare|turnstile|hcaptcha|recaptcha|人机验证|安全验证|滑动验证|拖动下方滑块|访问过于频繁|请求过于频繁",
        re.I,
    ),
)

_PRECHECK_PWD_PROMPT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"请输入(?:提取码|访问码|密码|分享密码)|输入(?:提取码|访问码)|需要(?:提取码|访问码)"
        r"|ShareLink\.InvalidPassword|need[_\s-]?passcode|need[_\s-]?pwd|needAccessCode|isNeedAccessCode"
        r"|\"has_pwd\"\s*:\s*true|\"(?:errno|code)\"\s*:\s*(?:41002|4100008)(?![0-9])"
        r"|receive_code|init-input|verify-form|提取文件",
        re.I,
    ),
)

_PRECHECK_REDIRECT_CODES: frozenset[int] = frozenset({301, 302, 303, 307, 308})
_PRECHECK_IDENTITY_QUERY_KEYS: frozenset[str] = frozenset({
    "surl", "id", "shareid", "share_id", "fid", "file_id", "link_id", "f", "d", "k", "uk", "code",
})


def _is_non_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True when *ip* is NOT a globally routable public IP address."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip.sixtofour is not None:
            ip = ip.sixtofour
        elif ip.teredo is not None or ip.is_site_local or ip in _NAT64_NET:
            return True
    if isinstance(ip, ipaddress.IPv4Address):
        if ip in _CGNAT_NET or ip in _BENCHMARK_NET:
            return True
    return bool(
        (not ip.is_global)
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_public_share_url(
    url: str,
    *,
    resolve_dns: bool = True,
    dns_resolver: Callable[[str], Iterable[str]] | None = None,
) -> tuple[bool, str]:
    """Validate that *url* is a public HTTP(S) endpoint, enforcing strict SSRF public-IP checks."""
    raw = str(url or "").strip()
    if not raw:
        return False, "链接为空"
    try:
        sp = urlsplit(raw)
    except ValueError:
        return False, "链接格式无效"
    scheme = (sp.scheme or "").lower()
    if scheme not in ("http", "https"):
        return False, "仅允许公开 HTTP(S) 链接"
    raw_host = (sp.hostname or "").strip()
    if not raw_host:
        return False, "链接缺少主机名"
    host = raw_host.rstrip(".").lower()
    if "%" in host:
        host = host.split("%", 1)[0]
    if not host:
        return False, "链接主机名无效"
    if (
        host in ("localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback")
        or host.endswith((".localhost", ".local", ".internal", ".lan", ".arpa", ".home.arpa"))
    ):
        return False, "SSRF 拦截：禁止访问本机或内网主机"

    # Literal IPv4 / IPv6 check
    try:
        lit_ip = ipaddress.ip_address(host)
    except ValueError:
        lit_ip = None
    if lit_ip is not None:
        if _is_non_public_ip(lit_ip):
            return False, "SSRF 拦截：禁止访问非公网 IP 地址"
        return True, ""

    # Catch obfuscated numeric IPv4 forms (decimal 2130706433, hex 0x7f000001, octal 0177.0.0.1, short 127.1)
    try:
        packed = socket.inet_aton(host)
    except OSError:
        packed = None
    if packed is not None:
        num_ip = ipaddress.IPv4Address(packed)
        if _is_non_public_ip(num_ip):
            return False, "SSRF 拦截：禁止访问非公网 IP 地址"
        return True, ""

    if dns_resolver is not None:
        try:
            resolved = [str(a).strip() for a in (dns_resolver(host) or ()) if str(a).strip()]
        except OSError as exc:
            return False, f"DNS 解析失败：{exc}"
        if not resolved:
            return False, "DNS 未返回有效公网地址"
        for addr in resolved:
            clean_addr = addr.split("%", 1)[0]
            try:
                ip_obj = ipaddress.ip_address(clean_addr)
            except ValueError:
                return False, "SSRF 拦截：DNS 返回非法地址"
            if _is_non_public_ip(ip_obj):
                return False, "SSRF 拦截：域名解析到内网或回环地址"
        return True, ""

    if resolve_dns:
        try:
            infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        except OSError:
            return False, "DNS 解析失败"
        if not infos:
            return False, "DNS 未返回有效公网地址"
        for info in infos:
            addr = str(info[4][0]).split("%", 1)[0]
            try:
                ip_obj = ipaddress.ip_address(addr)
            except ValueError:
                return False, "SSRF 拦截：DNS 返回非法地址"
            if _is_non_public_ip(ip_obj):
                return False, "SSRF 拦截：域名解析到内网或回环地址"
    return True, ""


def detect_share_link_platform(url: str, platform_hint: str = "") -> str:
    """Resolve canonical share-link platform across Baidu/Quark/Aliyun/UC/Tianyi/115 (+other netdisks)."""
    raw = str(url or "").strip()
    if raw:
        try:
            host = (urlsplit(raw if "://" in raw else f"https://{raw}").hostname or "").lower()
        except ValueError:
            host = ""
        if host:
            for plat, pat in _PRECHECK_PLATFORM_HOST_PATTERNS:
                if pat.search(host):
                    return plat
    hint_key = str(platform_hint or "").strip().lower()
    if hint_key in _PRECHECK_PLATFORM_ALIASES:
        return _PRECHECK_PLATFORM_ALIASES[hint_key]
    return normalize_platform(hint_key, raw)


def _canonical_precheck_cache_key(url: str, *, has_pwd: bool) -> str:
    try:
        sp = urlsplit(url)
        host = (sp.hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        path = re.sub(r"/{2,}", "/", sp.path or "").rstrip("/")
        q_pairs = sorted(
            (k.lower(), v.strip())
            for k, v in parse_qsl(sp.query, keep_blank_values=False)
            if k.lower() in _PRECHECK_IDENTITY_QUERY_KEYS and v.strip()
        )
        q_str = f"?{urlencode(q_pairs)}" if q_pairs else ""
        base = f"{host}{path}{q_str}" if host else url
    except ValueError:
        base = url
    return f"{base}|pwd={1 if has_pwd else 0}"


@dataclass(frozen=True)
class ShareLinkPrecheckResult:
    """Structured validity verdict returned by ``probe_share_link_status``."""

    url: str
    platform: str
    status: str = SHARE_LINK_STATUS_UNKNOWN
    label: str = SHARE_LINK_STATUS_LABELS[SHARE_LINK_STATUS_UNKNOWN]
    reason: str = ""
    http_status: int = 0
    checked_at: float = 0.0
    from_cache: bool = False


class ShareLinkPrecheckCache:
    """Thread-safe bounded LRU + TTL cache for share-link validity prechecks."""

    def __init__(
        self,
        max_entries: int = PRECHECK_MAX_CACHE_ENTRIES,
        *,
        valid_ttl_s: float = PRECHECK_VALID_TTL_S,
        expired_ttl_s: float = PRECHECK_EXPIRED_TTL_S,
        unknown_ttl_s: float = PRECHECK_UNKNOWN_TTL_S,
    ) -> None:
        self._max_entries = max(1, int(max_entries))
        self._valid_ttl_s = max(0.0, float(valid_ttl_s))
        self._expired_ttl_s = max(0.0, float(expired_ttl_s))
        self._unknown_ttl_s = max(0.0, float(unknown_ttl_s))
        self._lock = threading.RLock()
        self._store: OrderedDict[str, tuple[ShareLinkPrecheckResult, float]] = OrderedDict()

    @property
    def max_entries(self) -> int:
        return self._max_entries

    def __len__(self) -> int:
        with self._lock:
            return len(self._store)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()

    def get(self, key: str, *, now: float | None = None) -> ShareLinkPrecheckResult | None:
        if not key:
            return None
        cur = time.time() if now is None else float(now)
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return None
            res, exp_at = entry
            if cur >= exp_at:
                self._store.pop(key, None)
                return None
            self._store.move_to_end(key)
            return replace(res, from_cache=True)

    def put(self, key: str, result: ShareLinkPrecheckResult, *, now: float | None = None) -> None:
        if not key:
            return
        cur = time.time() if now is None else float(now)
        if result.status == SHARE_LINK_STATUS_EXPIRED:
            ttl = self._expired_ttl_s
        elif result.status in (SHARE_LINK_STATUS_VALID, SHARE_LINK_STATUS_VALID_WITH_PWD):
            ttl = self._valid_ttl_s
        else:
            ttl = self._unknown_ttl_s
        if ttl <= 0.0:
            return
        with self._lock:
            self._store[key] = (replace(result, from_cache=False), cur + ttl)
            self._store.move_to_end(key)
            while len(self._store) > self._max_entries:
                self._store.popitem(last=False)


_DEFAULT_SHARE_PRECHECK_CACHE = ShareLinkPrecheckCache(max_entries=PRECHECK_MAX_CACHE_ENTRIES)
_PRECHECK_POLITE_LOCK = threading.Lock()
_PRECHECK_HOST_LAST_MONO: OrderedDict[str, float] = OrderedDict()
_PRECHECK_SEM_LOCK = threading.Lock()
_PRECHECK_PLATFORM_SEMS: OrderedDict[str, threading.Semaphore] = OrderedDict()


def clear_share_link_precheck_cache() -> None:
    """Clear the process-level LRU share-link precheck cache."""
    _DEFAULT_SHARE_PRECHECK_CACHE.clear()


def _precheck_platform_sem(platform: str) -> threading.Semaphore:
    key = platform or "_default"
    with _PRECHECK_SEM_LOCK:
        sem = _PRECHECK_PLATFORM_SEMS.get(key)
        if sem is not None:
            _PRECHECK_PLATFORM_SEMS.move_to_end(key)
            return sem
        sem = threading.Semaphore(2)
        _PRECHECK_PLATFORM_SEMS[key] = sem
        while len(_PRECHECK_PLATFORM_SEMS) > 32:
            _PRECHECK_PLATFORM_SEMS.popitem(last=False)
        return sem


def _wait_polite_host_slot(host: str, interval_s: float) -> None:
    """Enforce a polite minimum per-host spacing without holding the lock across sleeps."""
    if interval_s <= 0.0 or not host:
        return
    wait_s = 0.0
    with _PRECHECK_POLITE_LOCK:
        now_m = time.monotonic()
        prev = _PRECHECK_HOST_LAST_MONO.get(host, 0.0)
        target = max(now_m, prev + interval_s)
        wait_s = max(0.0, target - now_m)
        _PRECHECK_HOST_LAST_MONO[host] = target
        _PRECHECK_HOST_LAST_MONO.move_to_end(host)
        while len(_PRECHECK_HOST_LAST_MONO) > 128:
            _PRECHECK_HOST_LAST_MONO.popitem(last=False)
    if wait_s > 0.0:
        time.sleep(min(wait_s, 2.0))


def _classify_share_http_response(
    platform: str,
    status_code: int,
    body: str,
    final_url: str,
    *,
    has_pwd: bool,
    saw_pwd_redirect: bool,
) -> tuple[str, str]:
    """Classify a read-only share HTTP response into valid / valid_with_pwd / expired / unknown."""
    snippet = (body or "")[:16384]
    if status_code in (404, 410):
        return SHARE_LINK_STATUS_EXPIRED, f"HTTP {status_code} 分享不存在"
    if status_code in (403, 429):
        return SHARE_LINK_STATUS_UNKNOWN, f"HTTP {status_code} 访问受限"
    if status_code < 200 or status_code >= 500:
        return SHARE_LINK_STATUS_UNKNOWN, f"HTTP {status_code} 暂不可达"

    if any(pat.search(snippet) for pat in _PRECHECK_EXPIRED_PATTERNS):
        return SHARE_LINK_STATUS_EXPIRED, "分享已失效或已取消"
    if any(pat.search(snippet) for pat in _PRECHECK_CHALLENGE_PATTERNS):
        return SHARE_LINK_STATUS_UNKNOWN, "触发安全验证"

    final_low = (final_url or "").lower()
    is_baidu_init = platform == "baidu" and "/share/init" in final_low
    has_pwd_prompt = saw_pwd_redirect or is_baidu_init or any(
        pat.search(snippet) for pat in _PRECHECK_PWD_PROMPT_PATTERNS
    )
    if has_pwd_prompt:
        return SHARE_LINK_STATUS_VALID_WITH_PWD, "需提取码访问" if not has_pwd else "有效（含提取码）"

    if not snippet.strip():
        return SHARE_LINK_STATUS_UNKNOWN, "响应为空待复验"

    if has_pwd:
        return SHARE_LINK_STATUS_VALID_WITH_PWD, "有效（含提取码）"
    return SHARE_LINK_STATUS_VALID, "分享在线有效"


def _fetch_share_precheck_http(
    url: str,
    *,
    proxy: str | None,
    timeout: float,
    dns_resolver: Callable[[str], Iterable[str]] | None,
) -> tuple[int, str, str, bool]:
    """Bounded read-only GET with manual redirect following & per-hop SSRF public-IP enforcement."""
    proxies = {"http": proxy, "https": proxy} if proxy else None
    cur_url = url
    saw_pwd_redirect = False
    conn_to = min(2.5, max(0.2, float(timeout)))
    read_to = max(0.2, float(timeout))
    with requests.Session() as sess:
        sess.trust_env = False
        for hop in range(PRECHECK_MAX_REDIRECTS + 1):
            ok_hop, reason_hop = validate_public_share_url(
                cur_url,
                resolve_dns=True,
                dns_resolver=dns_resolver,
            )
            if not ok_hop:
                raise ValueError(reason_hop)
            resp = sess.get(
                cur_url,
                headers={
                    "User-Agent": _PRECHECK_UA,
                    "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
                    "Accept-Encoding": "identity",
                    "Accept-Language": "zh-CN,zh;q=0.9",
                },
                proxies=proxies,
                timeout=(conn_to, read_to),
                stream=True,
                allow_redirects=False,
            )
            try:
                status = int(resp.status_code)
                loc = resp.headers.get("Location") or resp.headers.get("location") or ""
                if status in _PRECHECK_REDIRECT_CODES and loc:
                    if hop >= PRECHECK_MAX_REDIRECTS:
                        return status, "", str(resp.url or cur_url), saw_pwd_redirect
                    nxt_url = urljoin(cur_url, str(loc).strip())
                    ok_nxt, reason_nxt = validate_public_share_url(
                        nxt_url,
                        resolve_dns=True,
                        dns_resolver=dns_resolver,
                    )
                    if not ok_nxt:
                        raise ValueError(reason_nxt)
                    if "/share/init" in nxt_url.lower():
                        saw_pwd_redirect = True
                    cur_url = nxt_url
                    continue
                chunks: list[bytes] = []
                total = 0
                for chunk in resp.iter_content(chunk_size=8192):
                    if not chunk:
                        continue
                    total += len(chunk)
                    chunks.append(chunk[: max(0, PRECHECK_MAX_BODY_BYTES - (total - len(chunk)))])
                    if total >= PRECHECK_MAX_BODY_BYTES:
                        break
                raw = b"".join(chunks)
                enc = resp.encoding or "utf-8"
                if enc.lower() in ("iso-8859-1", "latin-1", "latin1"):
                    enc = "utf-8"
                text = raw.decode(enc, errors="replace")
                return status, text, str(resp.url or cur_url), saw_pwd_redirect
            finally:
                try:
                    resp.close()
                except OSError as exc:
                    _log.debug("share_precheck: response close skipped: %s", exc)
    return 0, "", cur_url, saw_pwd_redirect


def probe_share_link_status(
    url: str,
    *,
    password: str = "",
    platform: str = "",
    proxy: str | None = None,
    timeout: float = 4.0,
    fetcher: Callable | None = None,
    cache: ShareLinkPrecheckCache | None = None,
    use_cache: bool = True,
    dns_resolver: Callable[[str], Iterable[str]] | None = None,
    polite_interval_s: float | None = None,
    now: float | None = None,
) -> ShareLinkPrecheckResult:
    """Bounded, polite, LRU-cached background share-link validity precheck with SSRF public-IP validation.

    Classifies Baidu, Quark, Aliyun, UC, Tianyi (``cloud189``), and 115 (``115``) share links into:
    - ``valid`` (``有效``)
    - ``valid_with_pwd`` (``含提取码``)
    - ``expired`` (``已失效``)
    - ``unknown`` (``待验``)
    """
    from .netdisk_search_adapters import extract_share_code, strip_code_fragment

    raw_url = str(url or "").strip()
    cur_now = time.time() if now is None else float(now)
    detected_pwd = str(password or "").strip() or extract_share_code(raw_url)
    clean_url = strip_code_fragment(raw_url)
    plat = detect_share_link_platform(clean_url, platform)

    # Enforce strict SSRF public-IP validation BEFORE any cache lookup or HTTP call.
    # For live network calls (fetcher is None) or explicit dns_resolver, DNS resolution is validated too.
    ok_url, ssrf_reason = validate_public_share_url(
        clean_url,
        resolve_dns=(fetcher is None),
        dns_resolver=dns_resolver,
    )
    if not ok_url:
        return ShareLinkPrecheckResult(
            url=clean_url,
            platform=plat,
            status=SHARE_LINK_STATUS_UNKNOWN,
            label=SHARE_LINK_STATUS_LABELS[SHARE_LINK_STATUS_UNKNOWN],
            reason=ssrf_reason,
            http_status=0,
            checked_at=cur_now,
            from_cache=False,
        )

    has_pwd = bool(detected_pwd)
    active_cache = cache if cache is not None else _DEFAULT_SHARE_PRECHECK_CACHE
    cache_key = _canonical_precheck_cache_key(clean_url, has_pwd=has_pwd)
    if use_cache and active_cache is not None:
        cached = active_cache.get(cache_key, now=cur_now)
        if cached is not None:
            return cached

    host = (urlsplit(clean_url).hostname or "").lower()
    interval = (
        float(polite_interval_s)
        if polite_interval_s is not None
        else (0.0 if fetcher is not None else PRECHECK_DEFAULT_POLITE_INTERVAL_S)
    )

    sem = _precheck_platform_sem(plat)
    with sem:
        _wait_polite_host_slot(host, interval)
        saw_pwd_redirect = False
        try:
            if fetcher is not None:
                status_code, text, final_url = fetcher(
                    clean_url,
                    method="GET",
                    proxy=proxy,
                    timeout=timeout,
                    allow_private=False,
                )
                status_code = int(status_code)
                final_url = str(final_url or clean_url)
                if final_url and final_url != clean_url:
                    ok_final, reason_final = validate_public_share_url(
                        final_url,
                        resolve_dns=(dns_resolver is not None),
                        dns_resolver=dns_resolver,
                    )
                    if not ok_final:
                        return ShareLinkPrecheckResult(
                            url=clean_url,
                            platform=plat,
                            status=SHARE_LINK_STATUS_UNKNOWN,
                            label=SHARE_LINK_STATUS_LABELS[SHARE_LINK_STATUS_UNKNOWN],
                            reason=reason_final,
                            http_status=0,
                            checked_at=cur_now,
                            from_cache=False,
                        )
                    if "/share/init" in final_url.lower():
                        saw_pwd_redirect = True
            else:
                status_code, text, final_url, saw_pwd_redirect = _fetch_share_precheck_http(
                    clean_url,
                    proxy=proxy,
                    timeout=timeout,
                    dns_resolver=dns_resolver,
                )
        except ValueError as exc:
            # SSRF / malformed redirect errors are never cached
            return ShareLinkPrecheckResult(
                url=clean_url,
                platform=plat,
                status=SHARE_LINK_STATUS_UNKNOWN,
                label=SHARE_LINK_STATUS_LABELS[SHARE_LINK_STATUS_UNKNOWN],
                reason=str(exc)[:120],
                http_status=0,
                checked_at=cur_now,
                from_cache=False,
            )
        except Exception as exc:
            _log.debug("share_precheck: probe failed for host=%s: %s", host, exc)
            err_res = ShareLinkPrecheckResult(
                url=clean_url,
                platform=plat,
                status=SHARE_LINK_STATUS_UNKNOWN,
                label=SHARE_LINK_STATUS_LABELS[SHARE_LINK_STATUS_UNKNOWN],
                reason=str(exc)[:120] or "网络暂不可达",
                http_status=0,
                checked_at=cur_now,
                from_cache=False,
            )
            if use_cache and active_cache is not None:
                active_cache.put(cache_key, err_res, now=cur_now)
            return err_res

    st, reason = _classify_share_http_response(
        plat,
        status_code,
        text,
        final_url,
        has_pwd=has_pwd,
        saw_pwd_redirect=saw_pwd_redirect,
    )
    res = ShareLinkPrecheckResult(
        url=clean_url,
        platform=plat,
        status=st,
        label=SHARE_LINK_STATUS_LABELS.get(st, SHARE_LINK_STATUS_LABELS[SHARE_LINK_STATUS_UNKNOWN]),
        reason=reason,
        http_status=status_code,
        checked_at=cur_now,
        from_cache=False,
    )
    if use_cache and active_cache is not None:
        active_cache.put(cache_key, res, now=cur_now)
    return res


def probe_share_links_batch(
    items: Iterable[NetdiskHit | tuple[str, str, str]],
    *,
    max_items: int = 20,
    max_workers: int = 4,
    proxy: str | None = None,
    timeout: float = 4.0,
    fetcher: Callable | None = None,
    cache: ShareLinkPrecheckCache | None = None,
    use_cache: bool = True,
    stop=None,
    dns_resolver: Callable[[str], Iterable[str]] | None = None,
    polite_interval_s: float | None = None,
    on_result: Callable[[str, ShareLinkPrecheckResult], None] | None = None,
) -> dict[str, ShareLinkPrecheckResult]:
    """Run bounded, polite, LRU-cached share-link validity prechecks concurrently."""
    normalized: list[tuple[str, str, str, str]] = []
    seen_keys: set[str] = set()
    limit = max(1, min(64, int(max_items)))
    for entry in items or ():
        if isinstance(entry, NetdiskHit):
            if not entry.url or entry.platform == "bt":
                continue
            key, u, pwd, plat = entry.key, entry.url, entry.password, entry.platform
        elif isinstance(entry, tuple) and len(entry) >= 2:
            u = str(entry[0] or "").strip()
            pwd = str(entry[1] or "").strip()
            plat = str(entry[2] or "").strip() if len(entry) >= 3 else ""
            key = u
        else:
            continue
        if not u or not key or key in seen_keys:
            continue
        seen_keys.add(key)
        normalized.append((key, u, pwd, plat))
        if len(normalized) >= limit:
            break

    if not normalized:
        return {}

    def _is_stopped() -> bool:
        if stop is None:
            return False
        return bool(stop() if callable(stop) else stop.is_set())

    workers = max(1, min(4, int(max_workers), len(normalized)))
    results: dict[str, ShareLinkPrecheckResult] = {}
    stopped = False
    pool = ThreadPoolExecutor(max_workers=workers)
    futs: dict = {}
    try:
        futs = {
            pool.submit(
                probe_share_link_status,
                u,
                password=pwd,
                platform=plat,
                proxy=proxy,
                timeout=timeout,
                fetcher=fetcher,
                cache=cache,
                use_cache=use_cache,
                dns_resolver=dns_resolver,
                polite_interval_s=polite_interval_s,
            ): (key, u, plat)
            for key, u, pwd, plat in normalized
        }
        for fut in as_completed(futs):
            if _is_stopped():
                stopped = True
                break
            key, u, plat = futs[fut]
            try:
                res = fut.result()
            except Exception as exc:
                _log.debug("share_precheck: batch worker error for %s: %s", key, exc)
                res = ShareLinkPrecheckResult(
                    url=u,
                    platform=plat,
                    status=SHARE_LINK_STATUS_UNKNOWN,
                    label=SHARE_LINK_STATUS_LABELS[SHARE_LINK_STATUS_UNKNOWN],
                    reason=str(exc)[:96] or "校验异常",
                    checked_at=time.time(),
                )
            results[key] = res
            if on_result is not None and not _is_stopped():
                try:
                    on_result(key, res)
                except Exception as exc:
                    _log.debug("share_precheck: on_result callback error: %s", exc)
    finally:
        if stopped:
            for fut in futs:
                fut.cancel()
        pool.shutdown(wait=not stopped, cancel_futures=True)
    return results
