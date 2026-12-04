"""Reusable anti-risk-control session base for user-authorized private sites (Studio 9.0 P7).

Encapsulates the battle-tested safeguards validated in ``cnhifi_account`` & ``zlib_account``:
1. Windows DPAPI credential isolation (strict: a protect/unprotect failure raises instead of
   ever writing or accepting plaintext bytes on disk).
2. Strict serial pacing lock with human-like random jitter.
3. Bounded TTL in-memory LRU cache to prevent duplicate fetches.
4. Daily soft request budget + persistent 30-minute circuit breaker on 403/429/WAF markers.
   The cooldown deadline and the daily counter are merged into the encrypted payload and
   restored when a new instance is constructed, so restarting the app keeps the breaker open.
"""
from __future__ import annotations

from collections import OrderedDict
from .legacy_names import LEGACY_SITE_SESSION_KEY
from dataclasses import dataclass
from datetime import date
import json
from pathlib import Path
import random
import threading
import time
from typing import Any

from .proxy_secrets import DPAPISecrets, ProxySecretError, private_write


class SessionStoreError(RuntimeError):
    """Encrypted session storage is unavailable; no plaintext fallback is permitted."""


_SECRETS = DPAPISecrets()
# Reserved top-level key carrying risk-control state next to the caller's payload.

_STATE_KEY = "_cozone_session_state"


@dataclass(frozen=True)
class RiskControlPolicy:
    """Configurable pacing, budget, and circuit-breaker limits for a user-authorized site."""

    site_id: str
    origin: str
    store_filename: str
    min_interval: float = 2.5
    jitter: float = 0.6
    max_daily: int = 180
    risk_cooldown_sec: float = 1800.0
    max_cookies: int = 48
    search_cache_ttl: float = 300.0
    detail_cache_ttl: float = 900.0


class BoundedTTLCache:
    """Thread-safe bounded LRU cache with per-entry TTL expiration."""

    def __init__(self, max_items: int = 64, ttl_sec: float = 300.0):
        self._max_items = max(1, int(max_items))
        self._ttl_sec = max(1.0, float(ttl_sec))
        self._lock = threading.Lock()
        self._items: OrderedDict[str, tuple[float, Any]] = OrderedDict()

    def get(self, key: str, *, now: float | None = None) -> Any | None:
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            entry = self._items.get(key)
            if entry is None:
                return None
            exp, value = entry
            if ts >= exp:
                self._items.pop(key, None)
                return None
            self._items.move_to_end(key)
            return value

    def set(self, key: str, value: Any, *, ttl_sec: float | None = None, now: float | None = None) -> None:
        ts = time.monotonic() if now is None else float(now)
        ttl = self._ttl_sec if ttl_sec is None else max(1.0, float(ttl_sec))
        with self._lock:
            self._items[key] = (ts + ttl, value)
            self._items.move_to_end(key)
            while len(self._items) > self._max_items:
                self._items.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)


def dpapi_protect(raw: bytes) -> bytes:
    """Protect bytes with Windows DPAPI (CurrentUser scope).

    Strict mode: any DPAPI failure raises :class:`SessionStoreError`; there is no
    plaintext fallback (the old ``cookies._dpapi_protect`` probe never existed and
    silently persisted raw JSON).
    """
    try:
        protected = _SECRETS.protect(bytes(raw))
    except ProxySecretError as exc:
        raise SessionStoreError(str(exc)) from exc
    return protected.encode("ascii")


def dpapi_unprotect(blob: bytes) -> bytes:
    """Unprotect bytes written by :func:`dpapi_protect` (strict, raises on failure)."""
    try:
        encoded = bytes(blob).decode("ascii")
    except (UnicodeDecodeError, TypeError) as exc:
        raise SessionStoreError("加密会话存储格式无效") from exc
    try:
        return _SECRETS.unprotect(encoded)
    except ProxySecretError as exc:
        raise SessionStoreError(str(exc)) from exc


class SiteAccountSessionBase:
    """Reusable risk-control state machine (pacing lock, daily budget, persistent cooldown)."""

    def __init__(self, app_dir: str | Path, policy: RiskControlPolicy):
        self.app_dir = Path(app_dir)
        self.policy = policy
        self._io_lock = threading.Lock()
        self._last_request_mono: float = 0.0
        self._daily_day: str = date.today().isoformat()
        self._daily_count: int = 0
        self._cooldown_until: float = 0.0
        self._cooldown_reason: str = ""
        self._store_payload: dict[str, Any] = {}
        self.search_cache = BoundedTTLCache(max_items=32, ttl_sec=policy.search_cache_ttl)
        self.detail_cache = BoundedTTLCache(max_items=64, ttl_sec=policy.detail_cache_ttl)
        loaded = self.load_encrypted_json()
        if loaded is not None:
            self._store_payload = loaded

    @property
    def store_path(self) -> Path:
        return self.app_dir / self.policy.store_filename

    def _roll_daily(self) -> None:
        today = date.today().isoformat()
        if self._daily_day != today:
            self._daily_day = today
            self._daily_count = 0

    def _state_snapshot(self) -> dict[str, Any]:
        return {
            "cooldown_until": float(self._cooldown_until),
            "cooldown_reason": self._cooldown_reason,
            "daily_day": self._daily_day,
            "daily_count": int(self._daily_count),
        }

    def _restore_state(self, state: Any) -> None:
        if not isinstance(state, dict):
            return
        try:
            until = float(state.get("cooldown_until") or 0.0)
            day = str(state.get("daily_day") or "")
            count = int(state.get("daily_count") or 0)
        except (TypeError, ValueError):
            return
        self._cooldown_until = max(0.0, until)
        self._cooldown_reason = str(state.get("cooldown_reason") or "")[:200]
        self._daily_day = date.today().isoformat()
        # A stored counter only survives while it belongs to the current local day.
        self._daily_count = max(0, count) if day == self._daily_day else 0

    def _persist_state(self, payload: dict[str, Any] | None = None) -> None:
        data = dict(self._store_payload if payload is None else payload)
        self.save_encrypted_json(data)

    def remaining_cooldown(self, *, now: float | None = None) -> float:
        ts = time.time() if now is None else float(now)
        return max(0.0, self._cooldown_until - ts)

    def is_in_cooldown(self, *, now: float | None = None) -> bool:
        return self.remaining_cooldown(now=now) > 0.0

    def trigger_cooldown(self, reason: str, *, duration_sec: float | None = None, now: float | None = None) -> None:
        ts = time.time() if now is None else float(now)
        dur = self.policy.risk_cooldown_sec if duration_sec is None else max(1.0, float(duration_sec))
        self._cooldown_until = max(self._cooldown_until, ts + dur)
        self._cooldown_reason = str(reason or "触发站点风控保护")[:200]
        self._persist_state()

    def clear_cooldown(self) -> None:
        self._cooldown_until = 0.0
        self._cooldown_reason = ""
        self._persist_state()

    def check_budget_and_cooldown(self, *, now: float | None = None) -> tuple[bool, str]:
        """Return (allowed, error_reason) without performing any network IO."""
        rem = self.remaining_cooldown(now=now)
        if rem > 0.0:
            mins = max(1, int(round(rem / 60.0)))
            return False, f"{self.policy.site_id} 处于风控冷却保护中（约剩 {mins} 分钟）：{self._cooldown_reason}"
        self._roll_daily()
        if self._daily_count >= self.policy.max_daily:
            return False, f"{self.policy.site_id} 已达今日安全请求上限（{self.policy.max_daily} 次），明日自动恢复"
        return True, ""

    def pace_and_count(self, *, sleep_fn=time.sleep) -> None:
        """Enforce serial pacing (min_interval + random jitter) and increment the persisted daily budget."""
        with self._io_lock:
            now_mono = time.monotonic()
            if self._last_request_mono > 0.0:
                gap = now_mono - self._last_request_mono
                wait = self.policy.min_interval + random.uniform(0.0, max(0.0, self.policy.jitter)) - gap
                if wait > 0.0:
                    sleep_fn(wait)
            self._last_request_mono = time.monotonic()
            self._roll_daily()
            self._daily_count += 1
        self._persist_state()

    def save_encrypted_json(self, payload: dict[str, Any]) -> None:
        """Encrypt `payload` (plus risk-control state) and atomically replace the store."""
        if not isinstance(payload, dict):
            raise SessionStoreError("会话持久化 payload 必须为对象")
        data = dict(payload)
        data[_STATE_KEY] = self._state_snapshot()
        raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        blob = dpapi_protect(raw)
        self.app_dir.mkdir(parents=True, exist_ok=True)
        private_write(self.store_path, blob)
        self._store_payload = dict(payload)

    def load_encrypted_json(self) -> dict[str, Any] | None:
        """Decrypt the store and restore persisted risk-control state (strict)."""
        if not self.store_path.is_file():
            return None
        try:
            raw = dpapi_unprotect(self.store_path.read_bytes())
        except OSError as exc:
            raise SessionStoreError("无法读取加密会话存储") from exc
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise SessionStoreError("加密会话存储内容损坏") from exc
        if not isinstance(data, dict):
            raise SessionStoreError("加密会话存储内容损坏")
        previous_state = data.pop(LEGACY_SITE_SESSION_KEY, None)
        self._restore_state(data.pop(_STATE_KEY, previous_state))
        return data
