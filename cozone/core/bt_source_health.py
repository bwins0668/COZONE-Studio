"""Domestic no-proxy BT source reachability prober & 24h circuit breaker."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
import json
import os
from pathlib import Path
import time
from typing import Callable, Iterable
from urllib.parse import urlsplit

import requests

from .resource_models import ResourceSource
from .settings import app_dir

HEALTH_FILENAME = "bt_source_health.json"
DEFAULT_FAIL_THRESHOLD = 3
DEFAULT_COOLDOWN_SECONDS = 24 * 3600

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)


def _probe_url_of(source: ResourceSource) -> str:
    base = (source.navigation_url or source.search_url or "").strip()
    if not base:
        return ""
    if "{keyword}" in base:
        sp = urlsplit(base)
        if sp.scheme and sp.netloc:
            return f"{sp.scheme}://{sp.netloc}/"
    return base


def _http_probe(url: str, timeout: float = 4.5) -> tuple[bool, int, int, str]:
    """Direct (no-proxy) probe returning (ok, status_code, latency_ms, error)."""
    t0 = time.monotonic()
    try:
        with requests.Session() as sess:
            sess.trust_env = False
            resp = sess.get(
                url,
                headers={"User-Agent": _UA},
                timeout=(min(3.0, timeout), timeout),
                allow_redirects=True,
                stream=True,
            )
            ms = int((time.monotonic() - t0) * 1000)
            ok = 200 <= int(resp.status_code) < 400
            resp.close()
            return ok, int(resp.status_code), ms, "" if ok else f"HTTP {resp.status_code}"
    except Exception as exc:
        ms = int((time.monotonic() - t0) * 1000)
        return False, 0, ms, str(exc)[:120]


def probe_bt_sources(
    sources: Iterable[ResourceSource],
    *,
    timeout: float = 4.5,
    max_workers: int = 8,
    stop=None,
    fetcher: Callable[[str, float], tuple[bool, int, int, str]] | None = None,
) -> dict[str, dict]:
    """Concurrently probe BT sources directly (without proxy) to identify reachable domestic sources."""
    items = list(sources)
    fn = fetcher or _http_probe
    results: dict[str, dict] = {}

    def _one(src: ResourceSource) -> tuple[str, dict]:
        if stop is not None and (stop() if callable(stop) else stop.is_set()):
            return src.id, {"ok": False, "status": 0, "latency_ms": 0, "error": "cancelled"}
        if src.needs_proxy:
            return src.id, {"ok": False, "status": 0, "latency_ms": 0, "error": "needs_proxy"}
        url = _probe_url_of(src)
        if not url.startswith(("http://", "https://")):
            return src.id, {"ok": False, "status": 0, "latency_ms": 0, "error": "invalid_url"}
        ok, code, ms, err = fn(url, timeout)
        return src.id, {"ok": bool(ok), "status": int(code), "latency_ms": int(ms), "error": str(err or "")}

    with ThreadPoolExecutor(max_workers=min(max_workers, max(1, len(items)))) as pool:
        futs = [pool.submit(_one, s) for s in items]
        for fut in as_completed(futs):
            sid, info = fut.result()
            results[sid] = info
    return results


def apply_probe_selection(
    sources: Iterable[ResourceSource],
    probe_results: dict[str, dict],
) -> tuple[tuple[ResourceSource, ...], int, int]:
    """Enable reachable direct sources and disable unreachable ones; returns (updated, enabled_n, disabled_n)."""
    updated: list[ResourceSource] = []
    en_n = 0
    dis_n = 0
    for src in sources:
        info = probe_results.get(src.id)
        if info is None:
            updated.append(src)
            continue
        ok = bool(info.get("ok"))
        updated.append(replace(src, enabled=ok))
        if ok:
            en_n += 1
        else:
            dis_n += 1
    return tuple(updated), en_n, dis_n


class SourceCircuitBreaker:
    """Persists consecutive failure counts and silently cools down broken sources for 24h."""

    def __init__(
        self,
        base_dir: Path | None = None,
        *,
        fail_threshold: int = DEFAULT_FAIL_THRESHOLD,
        cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
    ):
        self._dir = Path(base_dir) if base_dir is not None else app_dir()
        self._threshold = max(1, int(fail_threshold))
        self._cooldown = max(60.0, float(cooldown_seconds))
        self._data: dict[str, dict] = self._load()

    @property
    def path(self) -> Path:
        return self._dir / HEALTH_FILENAME

    def _load(self) -> dict[str, dict]:
        if not self.path.is_file():
            return {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except Exception:
            return {}

    def save(self) -> bool:
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
            return True
        except OSError:
            return False

    def record_success(self, source_id: str) -> None:
        if source_id in self._data:
            self._data[source_id] = {"fails": 0, "cool_until": 0.0, "last_ok": time.time()}
            self.save()

    def record_failure(self, source_id: str, error: str = "", *, now: float | None = None) -> bool:
        """Increment failure streak; returns True when the source trips into cooldown."""
        ts = time.time() if now is None else float(now)
        cur = dict(self._data.get(source_id) or {})
        fails = int(cur.get("fails", 0) or 0) + 1
        tripped = fails >= self._threshold
        cur["fails"] = fails
        cur["last_error"] = str(error or "")[:160]
        if tripped:
            cur["cool_until"] = ts + self._cooldown
        self._data[source_id] = cur
        self.save()
        return tripped

    def is_cooled_down(self, source_id: str, *, now: float | None = None) -> bool:
        ts = time.time() if now is None else float(now)
        cur = self._data.get(source_id)
        if not isinstance(cur, dict):
            return False
        return float(cur.get("cool_until", 0.0) or 0.0) > ts

    def filter_active(self, sources: Iterable[ResourceSource], *, now: float | None = None) -> tuple[tuple[ResourceSource, ...], int]:
        """Return (sources with cooled-down ones temporarily disabled, skipped_count)."""
        out: list[ResourceSource] = []
        skipped = 0
        for s in sources:
            if s.enabled and self.is_cooled_down(s.id, now=now):
                out.append(replace(s, enabled=False))
                skipped += 1
            else:
                out.append(s)
        return tuple(out), skipped
