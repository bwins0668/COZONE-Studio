"""Multi-cluster hedged lossless audio router with EWMA telemetry & pluggable master bridges.

Provides :class:`HedgedLosslessResolver` for strict lossless-first routing across
heterogeneous audio clusters (CNHiFi DSD/24-bit direct bridges, healthy QingGateway
master/Hi-Res/lossless lines, GDStudio ``br=999/740`` across ``tencent/netease/kuwo/
kugou/migu/tidal/qobuz``):

- Per-cluster EWMA latency, smoothed Bayesian lossless hit rate, timeout tracking,
  and automatic failure cooldown.
- Strict lossless-first racing: a lossy result (MP3/AAC/320k/128k) NEVER preempts
  in-flight lossless clusters.
- Zero-overhead inline fast path when only one cluster candidate is active (``< 0.5ms``),
  and hedged parallel fan-out with cooperative cancellation when multiple clusters are
  available and the primary exceeds ``hedge_delay_s``.
- Thread-safe instance and process-global ``register_extra_lossless_resolver(name, fn)``
  hooks so external master bridges (e.g. CNHiFi DSD/24-bit bridge) plug in seamlessly.
"""
from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
import importlib
import inspect
import sys
import threading
import time
from typing import Any, Callable, Sequence
from urllib.parse import urlsplit

MIN_FULL_TRACK_BYTES: int = 1_200_000

_NETDISK_RESOLVER_NAME_TOKENS: tuple[str, ...] = (
    "cnhifi_direct_master",
    "direct_master",
    "netdisk",
    "baidu",
    "quark",
    "pan123",
    "115",
    "aliyun",
)
_NETDISK_RESOLVER_MODULE_TOKENS: tuple[str, ...] = (
    "cnhifi_direct_bridge",
    "music_stream_bridge",
)

LOSSLESS_TIER_ORDER: tuple[str, ...] = (
    "dsd_master",
    "jymaster",
    "hires",
    "lossless",
)

LOSSLESS_QUALITY_SET: frozenset[str] = frozenset(LOSSLESS_TIER_ORDER)

LOSSLESS_CODEC_SET: frozenset[str] = frozenset(
    {
        "dsd",
        "dsf",
        "dff",
        "flac",
        "wav",
        "wave",
        "ape",
        "wv",
        "tta",
        "tak",
        "aiff",
        "aif",
        "alac",
    }
)

LOSSY_CODEC_SET: frozenset[str] = frozenset({"mp3", "aac", "m4a", "ogg", "opus"})

LOSSLESS_QUALITY_RANK: dict[str, int] = {
    "dsd_master": 5,
    "jymaster": 4,
    "hires": 3,
    "lossless": 2,
    "exhigh": 1,
    "standard": 0,
}

_DEFAULT_PRIOR_LATENCY_MS = 180.0
_HIT_RATE_PENALTY_MS = 600.0
_CONSECUTIVE_FAIL_PENALTY_MS = 400.0
_COOLDOWN_PENALTY_MS = 100_000.0
_PRIORITY_BIAS_MS = 8.0


def is_lossless_quality(quality: str | None) -> bool:
    """Return True if *quality* represents a lossless, Hi-Res, or DSD/master tier."""
    return str(quality or "").strip().lower() in LOSSLESS_QUALITY_SET


def is_lossless_codec(codec: str | None) -> bool:
    """Return True if *codec* represents a lossless PCM or DSD audio format."""
    return str(codec or "").strip().lower() in LOSSLESS_CODEC_SET


def quality_rank(quality: str | None) -> int:
    """Return ordinal rank for comparing resolved stream qualities (higher is better)."""
    return LOSSLESS_QUALITY_RANK.get(str(quality or "").strip().lower(), 0)


def _load_live_clusters_module() -> Any | None:
    mod_name = "cozone.core.music_live_clusters"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    try:
        return importlib.import_module(mod_name)
    except Exception:
        return None


def _is_trusted_ephemeral_loopback_url(url: str) -> bool:
    """Return True for strict local ``http://127.0.0.1:<1024..65535>/...`` stream-bridge URLs."""
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return False
    return bool(
        parsed.scheme == "http"
        and (parsed.hostname or "").lower() == "127.0.0.1"
        and port is not None
        and 1024 <= port <= 65535
        and not parsed.username
        and not parsed.password
        and not parsed.fragment
        and (parsed.path or "").startswith("/")
    )


def _get_min_full_track_bytes() -> int:
    _mlc = _load_live_clusters_module()
    if _mlc is not None:
        val = getattr(_mlc, "MIN_FULL_TRACK_BYTES", None)
        if isinstance(val, int) and val > 0:
            return val
    return MIN_FULL_TRACK_BYTES


def is_trial_or_invalid_stream_url(url: str) -> bool:
    """Return True for empty, malformed, /404, or QQ RS02 18s trial stream URLs."""
    if not isinstance(url, str) or not url or len(url) > 8192 or url != url.strip():
        return True
    try:
        parsed = urlsplit(url)
    except ValueError:
        return True
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.fragment:
        return True
    path_low = (parsed.path or "").lower()
    if path_low.rstrip("/") == "/404" or "/404." in path_low:
        return True
    low = url.lower()
    if "ws.stream.qqmusic.qq.com/rs02" in low or "/rs02" in path_low:
        return True
    # Local in-process stream bridges (Bilibili header proxy / CNHiFi local Range bridge)
    # on 127.0.0.1:<ephemeral> are valid non-trial targets when callers explicitly allow
    # loopback; public-only callers still enforce validate_public_http_url separately.
    if _is_trusted_ephemeral_loopback_url(url):
        return False
    _mlc = _load_live_clusters_module()
    if _mlc is not None:
        try:
            checker = getattr(_mlc, "is_trial_or_invalid_stream_url", None)
            if callable(checker) and checker(url):
                return True
        except Exception:
            pass
    return False


def is_rejected_trial_stream(stream: Any, *, min_bytes: int | None = None) -> bool:
    """Return True if *stream* carries an invalid/trial URL or sub-threshold fixed byte size."""
    if stream is None:
        return True
    if isinstance(stream, dict):
        url = str(stream.get("url") or stream.get("stream_url") or "").strip()
        raw_size = stream.get("total_bytes")
        if raw_size is None:
            raw_size = stream.get("size_bytes")
    else:
        url = str(getattr(stream, "url", "") or getattr(stream, "stream_url", "") or "").strip()
        raw_size = getattr(stream, "total_bytes", None)
        if raw_size is None:
            raw_size = getattr(stream, "size_bytes", None)
    if is_trial_or_invalid_stream_url(url):
        return True
    if raw_size is not None and not isinstance(raw_size, bool):
        try:
            size_val = int(raw_size)
        except (TypeError, ValueError):
            size_val = None
        if size_val is not None:
            threshold = _get_min_full_track_bytes() if min_bytes is None else max(0, int(min_bytes))
            if 0 <= size_val < threshold:
                return True
    return False


def is_netdisk_probe_resolver(name: str, fn: Callable[..., Any] | None = None) -> bool:
    """Return True when an extra resolver probes netdisk providers (Baidu/Quark/115/CNHiFi bridge)."""
    if fn is not None:
        for attr in ("_is_netdisk_probe", "is_netdisk_probe"):
            flag = getattr(fn, attr, None)
            if isinstance(flag, bool):
                return flag
        mod = str(getattr(fn, "__module__", "") or "").lower()
        qname = str(getattr(fn, "__qualname__", "") or "").lower()
        if any(tok in mod for tok in _NETDISK_RESOLVER_MODULE_TOKENS):
            return True
        if "cnhifidirectmasterbridge" in qname:
            return True
    low_name = str(name or "").strip().lower()
    return any(tok in low_name for tok in _NETDISK_RESOLVER_NAME_TOKENS)


def is_stream_lossless(stream: Any) -> bool:
    """Return True when a ResolvedStream-like object or dict carries genuine lossless audio."""
    if stream is None or is_rejected_trial_stream(stream):
        return False
    if isinstance(stream, dict):
        q = str(stream.get("actual_quality") or stream.get("quality") or "").strip().lower()
        c = str(stream.get("codec") or "").strip().lower()
    else:
        q = str(getattr(stream, "actual_quality", "") or "").strip().lower()
        c = str(getattr(stream, "codec", "") or "").strip().lower()
    if c in LOSSY_CODEC_SET:
        return False
    if c in LOSSLESS_CODEC_SET:
        return True
    return q in LOSSLESS_QUALITY_SET


def _stream_rank_key(stream: Any) -> tuple[int, int]:
    if stream is None:
        return (-1, -1)
    if isinstance(stream, dict):
        q = str(stream.get("actual_quality") or stream.get("quality") or "").strip().lower()
        c = str(stream.get("codec") or "").strip().lower()
    else:
        q = str(getattr(stream, "actual_quality", "") or "").strip().lower()
        c = str(getattr(stream, "codec", "") or "").strip().lower()
    lossless_flag = 1 if is_stream_lossless(stream) else 0
    codec_bonus = 1 if c in ("dsf", "dff", "dsd") else 0
    return (lossless_flag, quality_rank(q) * 2 + codec_bonus)


def _is_cancelled(stop: Callable[[], bool] | None) -> bool:
    return bool(callable(stop) and stop())


def invoke_resolver_callable(
    fn: Callable[..., Any],
    *,
    track: Any = None,
    quality: str = "lossless",
    stop: Callable[[], bool] | None = None,
    explicit_cnhifi_request: bool | None = None,
) -> Any:
    """Adaptively invoke a cluster or extra lossless resolver callback across common signatures."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        if track is not None:
            return fn(track, quality, stop=stop)
        return fn(stop)

    params = list(sig.parameters.values())
    has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
    pos_params = [
        p for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    kw_names = {
        p.name for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    }

    if track is not None:
        args: list[Any] = []
        kwargs: dict[str, Any] = {}
        if pos_params or has_var_pos:
            args.append(track)
            if len(pos_params) >= 2 or has_var_pos:
                second_name = pos_params[1].name if len(pos_params) >= 2 else ""
                if second_name in ("stop", "cancel"):
                    args.append(stop)
                else:
                    args.append(quality)
            elif "quality" in kw_names:
                kwargs["quality"] = quality
            elif "tier" in kw_names:
                kwargs["tier"] = quality
        else:
            if "track" in kw_names or has_var_kw:
                kwargs["track"] = track
            if "quality" in kw_names or has_var_kw:
                kwargs["quality"] = quality
            elif "tier" in kw_names:
                kwargs["tier"] = quality

        already_passed_stop = len(pos_params) >= 2 and pos_params[1].name in ("stop", "cancel")
        if not already_passed_stop:
            if "stop" in kw_names or has_var_kw:
                if len(args) < 3 or (len(pos_params) >= 3 and pos_params[2].name != "stop"):
                    kwargs["stop"] = stop
            elif "cancel" in kw_names:
                kwargs["cancel"] = stop
        if explicit_cnhifi_request is not None and "explicit_cnhifi_request" in kw_names:
            kwargs["explicit_cnhifi_request"] = bool(explicit_cnhifi_request)
        return fn(*args, **kwargs)

    # Candidate callable (no track argument; takes () or (stop) or (stop=...)/(cancel=...))
    if not params:
        return fn()
    if "stop" in kw_names or has_var_kw:
        return fn(stop=stop)
    if "cancel" in kw_names:
        return fn(cancel=stop)
    if pos_params or has_var_pos:
        return fn(stop)
    return fn()


@dataclass
class ClusterTelemetry:
    """Per-cluster EWMA latency, lossless hit rate, and failure cooldown state."""

    cluster: str
    ewma_latency_ms: float = _DEFAULT_PRIOR_LATENCY_MS
    attempts: int = 0
    successes: int = 0
    lossless_hits: int = 0
    failures: int = 0
    timeouts: int = 0
    consecutive_failures: int = 0
    last_latency_ms: float = 0.0
    last_error: str = ""
    last_updated_mono: float = 0.0
    cooldown_until_mono: float = 0.0

    @property
    def lossless_hit_rate(self) -> float:
        """Laplace-smoothed lossless hit rate in (0, 1); starts neutral at 0.5."""
        return (self.lossless_hits + 1.0) / (self.attempts + 2.0)

    @property
    def raw_lossless_hit_rate(self) -> float:
        """Un-smoothed lossless hit rate in [0, 1]."""
        return (self.lossless_hits / self.attempts) if self.attempts > 0 else 0.0

    @property
    def success_rate(self) -> float:
        """Laplace-smoothed success rate in (0, 1); starts neutral at 0.5."""
        return (self.successes + 1.0) / (self.attempts + 2.0)

    def is_cooling_down(self, now: float | None = None) -> bool:
        t = time.monotonic() if now is None else now
        return self.cooldown_until_mono > t

    def score(self, now: float | None = None) -> float:
        """Compute effective routing cost in milliseconds (lower is preferred)."""
        base = self.ewma_latency_ms if self.attempts > 0 else _DEFAULT_PRIOR_LATENCY_MS
        cost = (
            base
            + (1.0 - self.lossless_hit_rate) * _HIT_RATE_PENALTY_MS
            + self.consecutive_failures * _CONSECUTIVE_FAIL_PENALTY_MS
        )
        if self.is_cooling_down(now):
            cost += _COOLDOWN_PENALTY_MS
        return cost

    def to_dict(self, now: float | None = None) -> dict[str, Any]:
        return {
            "cluster": self.cluster,
            "ewma_latency_ms": round(self.ewma_latency_ms, 2),
            "last_latency_ms": round(self.last_latency_ms, 2),
            "attempts": self.attempts,
            "successes": self.successes,
            "lossless_hits": self.lossless_hits,
            "failures": self.failures,
            "timeouts": self.timeouts,
            "consecutive_failures": self.consecutive_failures,
            "lossless_hit_rate": round(self.lossless_hit_rate, 4),
            "raw_lossless_hit_rate": round(self.raw_lossless_hit_rate, 4),
            "cooling_down": self.is_cooling_down(now),
            "score_ms": round(self.score(now), 2),
            "last_error": self.last_error,
        }


@dataclass(frozen=True)
class ExtraResolverSpec:
    """Registered external lossless/master resolver hook (e.g. CNHiFi direct bridge)."""

    name: str
    fn: Callable[..., Any]
    priority: int = 0
    is_netdisk_probe: bool = False


@dataclass(frozen=True)
class ClusterCandidate:
    """Single lossless cluster candidate submitted to :class:`HedgedLosslessResolver`."""

    cluster: str
    fn: Callable[..., Any]
    priority: int = 10
    lossless_capable: bool = True
    timeout_s: float | None = None


_GLOBAL_EXTRA_LOCK = threading.RLock()
_GLOBAL_EXTRA_RESOLVERS: dict[str, ExtraResolverSpec] = {}


def register_extra_lossless_resolver(
    name: str,
    fn: Callable[..., Any],
    *,
    priority: int = 0,
    is_netdisk_probe: bool | None = None,
) -> None:
    """Register a process-global extra lossless/master resolver (e.g. CNHiFi master bridge)."""
    clean_name = str(name or "").strip()
    if not clean_name:
        raise ValueError("Resolver name must be non-empty")
    if not callable(fn):
        raise TypeError("Resolver fn must be callable")
    netdisk_flag = (
        is_netdisk_probe_resolver(clean_name, fn)
        if is_netdisk_probe is None
        else bool(is_netdisk_probe)
    )
    with _GLOBAL_EXTRA_LOCK:
        _GLOBAL_EXTRA_RESOLVERS[clean_name] = ExtraResolverSpec(
            name=clean_name,
            fn=fn,
            priority=int(priority),
            is_netdisk_probe=netdisk_flag,
        )


def unregister_extra_lossless_resolver(name: str) -> bool:
    """Unregister a process-global extra lossless resolver by name."""
    clean_name = str(name or "").strip()
    if not clean_name:
        return False
    with _GLOBAL_EXTRA_LOCK:
        return _GLOBAL_EXTRA_RESOLVERS.pop(clean_name, None) is not None


def list_extra_lossless_resolvers() -> tuple[str, ...]:
    """Return names of process-global extra lossless resolvers ordered by (priority, name)."""
    with _GLOBAL_EXTRA_LOCK:
        specs = sorted(_GLOBAL_EXTRA_RESOLVERS.values(), key=lambda s: (s.priority, s.name))
        return tuple(s.name for s in specs)


def clear_extra_lossless_resolvers() -> None:
    """Remove all process-global extra lossless resolvers (primarily for test isolation)."""
    with _GLOBAL_EXTRA_LOCK:
        _GLOBAL_EXTRA_RESOLVERS.clear()


def _snapshot_global_extra_resolvers() -> dict[str, ExtraResolverSpec]:
    with _GLOBAL_EXTRA_LOCK:
        return dict(_GLOBAL_EXTRA_RESOLVERS)


class HedgedLosslessResolver:
    """Strict lossless-first hedged router with EWMA latency & hit-rate telemetry.

    Tracks per-cluster EWMA latency and lossless hit rates, prioritizes fast healthy
    lossless clusters, hedges stragglers after ``hedge_delay_s`` under bounded wall
    timeouts, and exposes pluggable ``register_extra_lossless_resolver`` hooks.
    """

    def __init__(
        self,
        *,
        ewma_alpha: float = 0.30,
        hedge_delay_s: float = 0.12,
        default_timeout_s: float = 3.5,
        max_workers: int = 6,
        cooldown_threshold: int = 3,
        cooldown_s: float = 120.0,
        include_global_extras: bool = True,
    ) -> None:
        self._ewma_alpha = max(0.05, min(0.95, float(ewma_alpha)))
        self._hedge_delay_s = max(0.0, float(hedge_delay_s))
        self._default_timeout_s = max(0.1, float(default_timeout_s))
        self._max_workers = max(1, min(16, int(max_workers)))
        self._cooldown_threshold = max(1, int(cooldown_threshold))
        self._cooldown_s = max(1.0, float(cooldown_s))
        self._include_global_extras = bool(include_global_extras)
        self._lock = threading.RLock()
        self._telemetry: dict[str, ClusterTelemetry] = {}
        self._extra_resolvers: dict[str, ExtraResolverSpec] = {}

    # ---- pluggable extra lossless resolver registry ----

    def register_extra_lossless_resolver(
        self,
        name: str,
        fn: Callable[..., Any],
        *,
        priority: int = 0,
        is_netdisk_probe: bool | None = None,
    ) -> None:
        """Register an instance-scoped extra lossless/master resolver (e.g. CNHiFi)."""
        clean_name = str(name or "").strip()
        if not clean_name:
            raise ValueError("Resolver name must be non-empty")
        if not callable(fn):
            raise TypeError("Resolver fn must be callable")
        netdisk_flag = (
            is_netdisk_probe_resolver(clean_name, fn)
            if is_netdisk_probe is None
            else bool(is_netdisk_probe)
        )
        with self._lock:
            self._extra_resolvers[clean_name] = ExtraResolverSpec(
                name=clean_name,
                fn=fn,
                priority=int(priority),
                is_netdisk_probe=netdisk_flag,
            )

    def unregister_extra_lossless_resolver(self, name: str) -> bool:
        """Remove an instance-scoped extra lossless resolver by name."""
        clean_name = str(name or "").strip()
        if not clean_name:
            return False
        with self._lock:
            return self._extra_resolvers.pop(clean_name, None) is not None

    def clear_extra_lossless_resolvers(self) -> None:
        """Clear all instance-scoped extra lossless resolvers."""
        with self._lock:
            self._extra_resolvers.clear()

    def get_extra_resolvers(self, *, include_netdisk_probes: bool = True) -> list[ExtraResolverSpec]:
        """Return merged extra resolvers (instance overrides global), sorted by priority."""
        merged: dict[str, ExtraResolverSpec] = {}
        if self._include_global_extras:
            merged.update(_snapshot_global_extra_resolvers())
        with self._lock:
            merged.update(self._extra_resolvers)
        specs = sorted(merged.values(), key=lambda s: (s.priority, s.name))
        if not include_netdisk_probes:
            specs = [
                s for s in specs
                if not s.is_netdisk_probe and not is_netdisk_probe_resolver(s.name, s.fn)
            ]
        return specs

    def list_extra_lossless_resolvers(self) -> tuple[str, ...]:
        """Return ordered names of all active extra lossless resolvers on this router."""
        return tuple(spec.name for spec in self.get_extra_resolvers())

    # ---- EWMA telemetry & cluster ranking ----

    def _get_or_create_unlocked(self, cluster: str) -> ClusterTelemetry:
        key = str(cluster or "").strip() or "unknown"
        stat = self._telemetry.get(key)
        if stat is None:
            stat = ClusterTelemetry(cluster=key)
            self._telemetry[key] = stat
        return stat

    def record_outcome(
        self,
        cluster: str,
        *,
        latency_ms: float,
        success: bool,
        lossless: bool,
        timed_out: bool = False,
        error: str = "",
        transport_error: bool | None = None,
    ) -> ClusterTelemetry:
        """Update per-cluster EWMA latency, lossless hit rate, and failure cooldown."""
        now = time.monotonic()
        clamped_ms = max(0.0, float(latency_ms))
        is_hard_err = (not success) if transport_error is None else bool(transport_error)
        with self._lock:
            stat = self._get_or_create_unlocked(cluster)
            if stat.attempts == 0:
                stat.ewma_latency_ms = clamped_ms
            else:
                alpha = self._ewma_alpha
                stat.ewma_latency_ms = alpha * clamped_ms + (1.0 - alpha) * stat.ewma_latency_ms
            stat.attempts += 1
            stat.last_latency_ms = clamped_ms
            stat.last_updated_mono = now
            if success:
                stat.successes += 1
                if lossless:
                    stat.lossless_hits += 1
                    stat.consecutive_failures = 0
                    stat.cooldown_until_mono = 0.0
                    stat.last_error = ""
                else:
                    # Resolved lossy when lossless was requested: not a transport outage,
                    # but does not count as a lossless hit.
                    stat.consecutive_failures = 0
                    stat.last_error = error or ""
            else:
                stat.failures += 1
                if timed_out:
                    stat.timeouts += 1
                stat.last_error = str(error or "")[:200]
                if timed_out or is_hard_err:
                    stat.consecutive_failures += 1
                    if timed_out or stat.consecutive_failures >= self._cooldown_threshold:
                        stat.cooldown_until_mono = now + self._cooldown_s
                else:
                    # Clean catalog miss (returned None without error): lowers hit rate
                    # smoothly without putting a healthy cluster into transport cooldown.
                    stat.consecutive_failures = 0
            return ClusterTelemetry(**stat.__dict__)

    def cluster_stats(self, cluster: str) -> ClusterTelemetry:
        """Return a copy of the current telemetry for *cluster*."""
        with self._lock:
            stat = self._telemetry.get(str(cluster or "").strip())
            if stat is None:
                return ClusterTelemetry(cluster=str(cluster or "").strip() or "unknown")
            return ClusterTelemetry(**stat.__dict__)

    def telemetry_snapshot(self) -> dict[str, dict[str, Any]]:
        """Return a JSON-safe snapshot of all observed cluster telemetry."""
        now = time.monotonic()
        with self._lock:
            return {name: stat.to_dict(now) for name, stat in sorted(self._telemetry.items())}

    def reset_telemetry(self) -> None:
        """Reset all per-cluster telemetry and cooldown state."""
        with self._lock:
            self._telemetry.clear()

    def rank_clusters(
        self,
        candidates: Sequence[ClusterCandidate],
        *,
        now: float | None = None,
    ) -> list[ClusterCandidate]:
        """Rank candidates: healthy lossless-capable clusters first, ordered by EWMA cost."""
        t_now = time.monotonic() if now is None else now
        with self._lock:
            stats_map = {k: ClusterTelemetry(**v.__dict__) for k, v in self._telemetry.items()}

        def _sort_key(pair: tuple[int, ClusterCandidate]) -> tuple[int, int, float, int, int]:
            idx, cand = pair
            stat = stats_map.get(cand.cluster) or ClusterTelemetry(cluster=cand.cluster)
            cooling = 1 if stat.is_cooling_down(t_now) else 0
            lossless_tier = 0 if cand.lossless_capable else 1
            eff_cost = stat.score(t_now) + float(cand.priority) * _PRIORITY_BIAS_MS
            return (cooling, lossless_tier, eff_cost, cand.priority, idx)

        ordered = sorted(enumerate(candidates), key=_sort_key)
        return [cand for _idx, cand in ordered]

    # ---- strict lossless-first hedged execution ----

    def race_lossless(
        self,
        candidates: Sequence[ClusterCandidate],
        *,
        requested_tier: str = "lossless",
        stop: Callable[[], bool] | None = None,
        timeout_s: float | None = None,
        hedge_delay_s: float | None = None,
        normalize_result: Callable[[str, Any], Any] | None = None,
        min_bytes: int | None = None,
    ) -> tuple[Any | None, Any | None]:
        """Race lossless candidates and return ``(best_lossless, best_lossy)``.

        - Never lets a lossy stream preempt remaining lossless candidates.
        - Single candidate runs inline on the calling thread (zero thread-pool overhead).
        - Multi-candidate runs #1 immediately, hedges remaining candidates after
          ``hedge_delay_s`` (or immediately if #1 misses/fails/returns lossy),
          and cancels all slower stragglers on the first lossless hit.
        """
        _ = requested_tier
        if not candidates or _is_cancelled(stop):
            return None, None

        t_now = time.monotonic()
        ranked = self.rank_clusters(candidates, now=t_now)
        # Skip cooling-down clusters when healthy lossless clusters exist
        healthy = [c for c in ranked if not self.cluster_stats(c.cluster).is_cooling_down(t_now)]
        active = healthy if healthy else ranked

        wall_budget = self._default_timeout_s if timeout_s is None else max(0.05, float(timeout_s))
        hedge_delay = self._hedge_delay_s if hedge_delay_s is None else max(0.0, float(hedge_delay_s))

        def _eval_candidate(cand: ClusterCandidate, local_stop: Callable[[], bool]) -> tuple[Any | None, bool, float, str]:
            t0 = time.perf_counter()
            try:
                raw = invoke_resolver_callable(cand.fn, stop=local_stop)
            except Exception as exc:
                dt_ms = (time.perf_counter() - t0) * 1000.0
                err_txt = str(exc)
                timed_out = isinstance(exc, TimeoutError) or any(
                    tok in err_txt.lower() for tok in ("timed out", "timeout", "网关请求超时")
                )
                self.record_outcome(
                    cand.cluster,
                    latency_ms=dt_ms,
                    success=False,
                    lossless=False,
                    timed_out=timed_out,
                    error=err_txt,
                )
                return None, False, dt_ms, err_txt

            dt_ms = (time.perf_counter() - t0) * 1000.0
            res = normalize_result(cand.cluster, raw) if callable(normalize_result) else raw
            if res is None:
                self.record_outcome(
                    cand.cluster,
                    latency_ms=dt_ms,
                    success=False,
                    lossless=False,
                    timed_out=False,
                    error="miss",
                    transport_error=False,
                )
                return None, False, dt_ms, ""

            if is_rejected_trial_stream(res, min_bytes=min_bytes):
                self.record_outcome(
                    cand.cluster,
                    latency_ms=dt_ms,
                    success=False,
                    lossless=False,
                    timed_out=False,
                    error="rejected_trial_clip",
                    transport_error=False,
                )
                return None, False, dt_ms, "rejected_trial_clip"

            lossless_ok = is_stream_lossless(res)
            self.record_outcome(
                cand.cluster,
                latency_ms=dt_ms,
                success=True,
                lossless=lossless_ok,
                timed_out=False,
                error="",
            )
            return res, lossless_ok, dt_ms, ""

        # Fast inline path for single candidate (avoids ThreadPoolExecutor overhead; <0.5ms)
        if len(active) == 1:
            local_stop = stop if callable(stop) else (lambda: False)
            res, lossless_ok, _dt, _err = _eval_candidate(active[0], local_stop)
            if res is None:
                return None, None
            return (res, None) if lossless_ok else (None, res)

        cancel_ev = threading.Event()

        def _worker_stop() -> bool:
            return cancel_ev.is_set() or _is_cancelled(stop)

        best_lossless: Any | None = None
        best_lossy: Any | None = None
        deadline = time.monotonic() + wall_budget
        max_workers = min(self._max_workers, len(active))
        pool = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="cozone-lossless-hedge")
        pending: dict[Any, ClusterCandidate] = {}
        try:
            # Launch #1 ranked cluster immediately
            first = active[0]
            remaining_queue = list(active[1:])
            pending[pool.submit(_eval_candidate, first, _worker_stop)] = first
            hedged_launched = False
            hedge_at = time.monotonic() + hedge_delay

            while pending or remaining_queue:
                now = time.monotonic()
                rem_wall = deadline - now
                if rem_wall <= 0.0 or _is_cancelled(stop):
                    cancel_ev.set()
                    break

                # Launch hedged backup clusters once hedge_delay elapses, primary finished without lossless,
                # or a worker slot freed up after hedging began.
                if remaining_queue and (
                    not pending
                    or (hedged_launched and len(pending) < max_workers)
                    or (not hedged_launched and now >= hedge_at)
                ):
                    hedged_launched = True
                    while remaining_queue and len(pending) < max_workers:
                        nxt = remaining_queue.pop(0)
                        pending[pool.submit(_eval_candidate, nxt, _worker_stop)] = nxt

                if not pending:
                    break

                wait_to = rem_wall
                if remaining_queue and not hedged_launched:
                    wait_to = min(wait_to, max(0.005, hedge_at - now))
                if stop is not None:
                    wait_to = min(wait_to, 0.04)

                done, _still = wait(set(pending.keys()), timeout=max(0.001, wait_to), return_when=FIRST_COMPLETED)
                if not done:
                    continue

                for fut in done:
                    _cand = pending.pop(fut, None)
                    try:
                        res, lossless_ok, _dt, _err = fut.result()
                    except Exception:
                        continue
                    if res is None:
                        continue
                    if lossless_ok:
                        if best_lossless is None or _stream_rank_key(res) > _stream_rank_key(best_lossless):
                            best_lossless = res
                    else:
                        if best_lossy is None or _stream_rank_key(res) > _stream_rank_key(best_lossy):
                            best_lossy = res

                # Strict lossless-first: return immediately ONLY on a lossless hit!
                if best_lossless is not None:
                    cancel_ev.set()
                    break

                # If #1 missed/returned lossy before hedge_delay, hedge backups immediately
                if remaining_queue and not hedged_launched:
                    hedged_launched = True
                    while remaining_queue and len(pending) < max_workers:
                        nxt = remaining_queue.pop(0)
                        pending[pool.submit(_eval_candidate, nxt, _worker_stop)] = nxt

            # Record timeout telemetry for any still-pending clusters that missed wall_budget
            if best_lossless is None and not _is_cancelled(stop) and pending:
                elapsed_ms = wall_budget * 1000.0
                for _fut, timed_cand in pending.items():
                    self.record_outcome(
                        timed_cand.cluster,
                        latency_ms=elapsed_ms,
                        success=False,
                        lossless=False,
                        timed_out=True,
                        error="hedge_wall_timeout",
                    )
        finally:
            cancel_ev.set()
            for fut in pending:
                fut.cancel()
            pool.shutdown(wait=False, cancel_futures=True)

        if _is_cancelled(stop):
            return None, None
        return best_lossless, best_lossy

    def resolve_lossless(
        self,
        candidates: Sequence[ClusterCandidate],
        *,
        requested_tier: str = "lossless",
        stop: Callable[[], bool] | None = None,
        timeout_s: float | None = None,
        hedge_delay_s: float | None = None,
        normalize_result: Callable[[str, Any], Any] | None = None,
        min_bytes: int | None = None,
    ) -> Any | None:
        """Convenience wrapper returning the winning lossless stream (or None if all miss)."""
        best_lossless, _best_lossy = self.race_lossless(
            candidates,
            requested_tier=requested_tier,
            stop=stop,
            timeout_s=timeout_s,
            hedge_delay_s=hedge_delay_s,
            normalize_result=normalize_result,
            min_bytes=min_bytes,
        )
        return best_lossless


__all__ = [
    "ClusterCandidate",
    "ClusterTelemetry",
    "ExtraResolverSpec",
    "HedgedLosslessResolver",
    "LOSSLESS_CODEC_SET",
    "LOSSLESS_QUALITY_RANK",
    "LOSSLESS_QUALITY_SET",
    "LOSSLESS_TIER_ORDER",
    "MIN_FULL_TRACK_BYTES",
    "clear_extra_lossless_resolvers",
    "invoke_resolver_callable",
    "is_lossless_codec",
    "is_lossless_quality",
    "is_netdisk_probe_resolver",
    "is_rejected_trial_stream",
    "is_stream_lossless",
    "is_trial_or_invalid_stream_url",
    "list_extra_lossless_resolvers",
    "quality_rank",
    "register_extra_lossless_resolver",
    "unregister_extra_lossless_resolver",
]
