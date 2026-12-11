"""Domestic no-proxy BT source reachability prober & 24h circuit breaker."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
import ipaddress
import json
from pathlib import Path
import socket
import time
from typing import Callable, Iterable
from urllib.parse import urljoin, urlsplit

import requests

from . import durable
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


def _is_non_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif ip.sixtofour is not None:
            ip = ip.sixtofour
        elif ip.teredo is not None:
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


def _is_loopback_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(ip.is_loopback)


def _validate_probe_target(url: str, *, allow_literal_loopback: bool = True) -> tuple[bool, bool, str]:
    """Validate probe target against DNS rebinding / private-IP SSRF while allowing literal 127.0.0.1/::1."""
    sp = urlsplit(str(url or "").strip())
    if sp.scheme.lower() not in ("http", "https"):
        return False, False, "invalid_scheme"
    host = (sp.hostname or "").strip().lower()
    if not host:
        return False, False, "missing_host"
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        if host in ("localhost", "localhost.localdomain") or host.endswith((".local", ".internal", ".localhost")):
            return False, False, "private_host_blocked"
        try:
            infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        except OSError as exc:
            return False, False, f"dns_error:{str(exc)[:80]}"
        if not infos:
            return False, False, "dns_empty"
        for info in infos:
            addr = str(info[4][0]).split("%", 1)[0]
            try:
                ip = ipaddress.ip_address(addr)
            except ValueError:
                return False, False, "invalid_resolved_ip"
            if _is_non_public_ip(ip):
                return False, False, "private_ip_blocked"
        return True, False, ""
    else:
        if _is_loopback_ip(literal):
            if allow_literal_loopback:
                return True, True, ""
            return False, False, "loopback_redirect_blocked"
        if _is_non_public_ip(literal):
            return False, False, "private_ip_blocked"
        return True, False, ""


def _http_probe(url: str, timeout: float = 4.5) -> tuple[bool, int, int, str]:
    """Direct (no-proxy) probe returning (ok, status_code, latency_ms, error)."""
    t0 = time.monotonic()
    ok_target, origin_is_loopback, err_msg = _validate_probe_target(url, allow_literal_loopback=True)
    if not ok_target:
        ms = int((time.monotonic() - t0) * 1000)
        return False, 0, ms, err_msg
    try:
        with requests.Session() as sess:
            sess.trust_env = False
            cur_url = url
            for hop in range(6):
                resp = sess.get(
                    cur_url,
                    headers={"User-Agent": _UA},
                    timeout=(min(3.0, timeout), timeout),
                    allow_redirects=False,
                    stream=True,
                )
                try:
                    code = int(resp.status_code)
                    loc = resp.headers.get("Location") or ""
                    if code in (301, 302, 303, 307, 308) and loc:
                        if hop >= 5:
                            ms = int((time.monotonic() - t0) * 1000)
                            return False, code, ms, "too_many_redirects"
                        nxt = urljoin(cur_url, loc.strip())
                        ok_nxt, _is_lb, nxt_err = _validate_probe_target(
                            nxt, allow_literal_loopback=origin_is_loopback
                        )
                        if not ok_nxt:
                            ms = int((time.monotonic() - t0) * 1000)
                            return False, 0, ms, nxt_err
                        cur_url = nxt
                        continue
                    ms = int((time.monotonic() - t0) * 1000)
                    ok = 200 <= code < 400
                    return ok, code, ms, "" if ok else f"HTTP {code}"
                finally:
                    resp.close()
            ms = int((time.monotonic() - t0) * 1000)
            return False, 0, ms, "too_many_redirects"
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
            durable.atomic_write_text(self.path, json.dumps(self._data, ensure_ascii=False, indent=2))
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
