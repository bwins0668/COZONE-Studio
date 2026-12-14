"""Netdisk source health tracker (30-min circuit breaker), title hit grouping, and remote feed sync."""
from __future__ import annotations

from dataclasses import dataclass, replace
import json
import math
from pathlib import Path
import re
import threading
import time
from typing import Callable, Iterable

from .netdisk_search_models import (
    LOGIN_FREE_PLATFORMS,
    MAX_NETDISK_SOURCES,
    NetdiskHit,
    NetdiskSource,
    rank_netdisk_hits,
)
from .durable import atomic_write_text
from .settings import app_dir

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
        except Exception:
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
