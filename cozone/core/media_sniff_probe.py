"""Media sniff probing and ranking (P5): size / duration / resolution facts for discovered candidates.

Observation only — a probe result is never a transfer verdict.  Direct files are sized by HEAD
Content-Length, else a ``Range: bytes=0-0`` request whose ``Content-Range`` total is the only
trusted answer (a 200 full body or text/html is not a size).  HLS masters pick the highest
bandwidth variant and estimate size from bandwidth × duration; media playlists sum EXTINF and
may estimate from the first segment.  DRM (SAMPLE-AES / non-identity KEYFORMAT) and live lists
are flagged, never fetched for decryption.  Ranking follows duration × 1e9 + size (duration
first); short / small items group as previews.  Original implementation; the probing rules are
protocol facts observed in an AGPL-3.0 reference, no code ported.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import ipaddress
import logging
import re
import threading
import time
from typing import Callable, Optional
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

_log = logging.getLogger(__name__)

MAX_PLAYLIST_BYTES = 2 * 1024 * 1024
MAX_SEGMENTS = 20000
MAX_REDIRECTS = 5
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_SENSITIVE_QUERY_TOKENS = ("token", "auth", "sig", "key", "cookie", "jwt", "session")
_NUMERIC_LABEL = re.compile(r"^(?:0[xX][0-9a-fA-F]+|[0-9]+)$")
_IPV6_NAT64 = ipaddress.ip_network("64:ff9b::/96")
PREVIEW_SECONDS = 30.0
PREVIEW_BYTES = 2 * 1024 * 1024
_EXTINF = re.compile(r"#EXTINF:\s*([0-9]+(?:\.[0-9]+)?)")
_STREAM_INF = re.compile(r"#EXT-X-STREAM-INF:(.*)")
_BANDWIDTH = re.compile(r"BANDWIDTH=(\d+)")
_RESOLUTION = re.compile(r"RESOLUTION=(\d+)x(\d+)")
_KEY = re.compile(r"#EXT-X-KEY:(.*)")
_METHOD = re.compile(r"METHOD=([A-Za-z0-9-]+)")
_KEYFORMAT = re.compile(r'KEYFORMAT="([^"]*)"')
_URI_ATTR = re.compile(r'URI="([^"]*)"')


@dataclass(frozen=True)
class FetchReply:
    status: int
    headers: dict
    body: bytes
    url: str = ""

    def header(self, name: str) -> str:
        low = name.lower()
        for key, value in self.headers.items():
            if key.lower() == low:
                return str(value)
        return ""


@dataclass(frozen=True)
class ProbeInfo:
    size_bytes: Optional[int] = None
    estimated: bool = False
    duration: Optional[float] = None
    height: Optional[int] = None
    drm: bool = False
    live: bool = False
    failed: bool = False


Fetch = Callable[..., FetchReply]


class _CancelGuard:
    """Wrap caller cancellation callbacks so exceptions raised inside fetch are never swallowed."""

    def __init__(self, check: Optional[Callable]):
        self._check = check
        self.triggered: Optional[BaseException] = None

    def __call__(self) -> None:
        if self.triggered is not None:
            raise self.triggered
        if self._check is None:
            return
        try:
            self._check()
        except BaseException as exc:
            self.triggered = exc
            raise


def _is_sensitive_query_key(name: str) -> bool:
    low = str(name or "").strip().lower()
    return bool(low) and any(tok in low for tok in _SENSITIVE_QUERY_TOKENS)


def redact_url_for_log(url: str) -> str:
    """Redact credentials, fragments, and sensitive query parameters before logging any URL."""
    if not isinstance(url, str):
        return "[invalid-url]"
    raw = url.strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
        scheme = parts.scheme.lower()
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        return "[invalid-url]"
    if host:
        authority = f"[{host}]" if ":" in host else host
        if port is not None:
            authority += f":{port}"
    else:
        authority = ""
    redacted_query = ""
    if parts.query:
        pairs = [
            (k, "REDACTED" if _is_sensitive_query_key(k) else v)
            for k, v in parse_qsl(parts.query, keep_blank_values=True)
        ]
        redacted_query = urlencode(pairs, doseq=True)
    path = parts.path or ("/" if authority else "")
    return urlunsplit((scheme, authority, path, redacted_query, ""))


def _origin_referer(source_url: str) -> str:
    """Origin-only Referer (scheme://host[:port]/); never leak page paths, queries or credentials."""
    if not source_url or not isinstance(source_url, str):
        return ""
    try:
        parts = urlsplit(source_url)
        scheme = parts.scheme.lower()
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        return ""
    if scheme not in ("http", "https") or not host:
        return ""
    authority = f"[{host}]" if ":" in host else host
    if port is not None:
        authority += f":{port}"
    return urlunsplit((scheme, authority, "/", "", ""))


def _validate_probe_url(url: str) -> tuple[str, str]:
    """Reject non-HTTP(S), credentials, localhost and private/loopback/link-local literal IPs."""
    if not isinstance(url, str) or not 1 <= len(url) <= 8192:
        raise ValueError("探测地址无效或过长")
    if any(ord(c) <= 32 or ord(c) == 127 for c in url) or "\\" in url:
        raise ValueError("探测地址含无效字符")
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    host = parts.hostname or ""
    if scheme not in ("http", "https") or not host or parts.username is not None or parts.password is not None:
        raise ValueError("探测仅允许不含凭据的 HTTP(S) 地址")
    if "%" in host:
        raise ValueError("探测地址主机无效")
    port = parts.port
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("探测地址端口无效")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        try:
            encoded = host.rstrip(".").encode("idna").decode("ascii").lower()
        except UnicodeError as exc:
            raise ValueError("探测地址主机编码无效") from exc
        if (not encoded or encoded == "localhost"
                or encoded.endswith((".localhost", ".local", ".internal"))
                or any(not (c.isalnum() or c in ".-") for c in encoded)):
            raise ValueError("探测拒绝本地或无效主机名")
        labels = encoded.split(".")
        if labels and all(_NUMERIC_LABEL.fullmatch(label) for label in labels):
            raise ValueError("探测拒绝非标准数字 IP 主机")
    else:
        if address.version == 6 and address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        if address.version == 6 and (
            address.is_site_local or address.sixtofour is not None
            or address.teredo is not None or address in _IPV6_NAT64
        ):
            raise ValueError("探测拒绝非公网 IPv6 地址")
        if (not address.is_global or address.is_private or address.is_loopback
                or address.is_link_local or address.is_multicast or address.is_reserved
                or address.is_unspecified):
            raise ValueError("探测拒绝回环、内网或链路本地地址")
    normalized = urlunsplit((scheme, parts.netloc, parts.path or "/", parts.query, ""))
    return normalized, scheme


def default_fetcher(
    *,
    proxy: Optional[str] = None,
    timeout: float = 12.0,
    check: Optional[Callable] = None,
) -> Fetch:
    """A bounded requests fetcher for probing (HEAD or Range GET); validates URLs, redirects & deadlines."""
    import requests

    session = requests.Session()
    session.trust_env = False
    if proxy:
        session.proxies = {"http": proxy, "https": proxy}

    cancelled = threading.Event()
    base_guard = check if isinstance(check, _CancelGuard) else _CancelGuard(check)

    def _abort_if_needed(local_guard: Optional[_CancelGuard] = None) -> None:
        if cancelled.is_set():
            raise TimeoutError("探测请求已取消")
        base_guard()
        if local_guard is not None and local_guard is not base_guard:
            local_guard()

    def fetch(
        method: str,
        url: str,
        *,
        headers: Optional[dict] = None,
        range_header: Optional[str] = None,
        check: Optional[Callable] = None,
        timeout_override: Optional[float] = None,
    ) -> FetchReply:
        eff_timeout = float(timeout if timeout_override is None else timeout_override)
        if eff_timeout <= 0:
            raise TimeoutError("探测请求超时")
        deadline = time.monotonic() + eff_timeout
        local_guard = (
            check
            if isinstance(check, _CancelGuard)
            else (_CancelGuard(check) if check is not None else None)
        )
        _abort_if_needed(local_guard)
        current_url, current_scheme = _validate_probe_url(url)
        cur_method = method
        for hop in range(MAX_REDIRECTS + 1):
            _abort_if_needed(local_guard)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _log.debug("probe timeout before request url=%s", redact_url_for_log(current_url))
                raise TimeoutError("探测请求超时")
            sent = dict(headers or {})
            if range_header:
                sent["Range"] = range_header
            req_timeout = (remaining, remaining)
            with session.request(
                cur_method,
                current_url,
                headers=sent,
                allow_redirects=False,
                stream=True,
                timeout=req_timeout,
            ) as response:
                _abort_if_needed(local_guard)
                location = response.headers.get("Location")
                if response.status_code in _REDIRECT_STATUSES and location:
                    raw_next = urljoin(current_url, location)
                    if hop >= MAX_REDIRECTS:
                        _log.warning(
                            "probe redirect limit exceeded hop=%d status=%d from=%s to=%s",
                            hop + 1,
                            response.status_code,
                            redact_url_for_log(current_url),
                            redact_url_for_log(raw_next),
                        )
                        raise ValueError("探测重定向次数超过限制")
                    try:
                        next_url, next_scheme = _validate_probe_url(raw_next)
                    except ValueError:
                        _log.warning(
                            "probe redirect blocked hop=%d status=%d from=%s to=%s",
                            hop + 1,
                            response.status_code,
                            redact_url_for_log(current_url),
                            redact_url_for_log(raw_next),
                        )
                        raise
                    if current_scheme == "https" and next_scheme != "https":
                        _log.warning(
                            "probe redirect downgrade blocked hop=%d status=%d from=%s to=%s",
                            hop + 1,
                            response.status_code,
                            redact_url_for_log(current_url),
                            redact_url_for_log(next_url),
                        )
                        raise ValueError("探测拒绝从 HTTPS 降级重定向到 HTTP")
                    _log.debug(
                        "probe redirect hop=%d status=%d from=%s to=%s",
                        hop + 1,
                        response.status_code,
                        redact_url_for_log(current_url),
                        redact_url_for_log(next_url),
                    )
                    if response.status_code == 303 and cur_method != "HEAD":
                        cur_method = "GET"
                    current_url, current_scheme = next_url, next_scheme
                    continue
                body = bytearray()
                if cur_method != "HEAD":
                    if range_header:
                        # A server that ignores Range: bytes=0-0 and answers 200 OK would stream the
                        # whole media file; we only need response headers, so stop without reading body.
                        if response.status_code == 206:
                            for chunk in response.iter_content(1024):
                                _abort_if_needed(local_guard)
                                if time.monotonic() >= deadline:
                                    _log.debug(
                                        "probe range read timeout url=%s",
                                        redact_url_for_log(current_url),
                                    )
                                    response.close()
                                    raise TimeoutError("探测读取超时")
                                body.extend(chunk)
                                if len(body) >= 1024:
                                    break
                    else:
                        for chunk in response.iter_content(64 * 1024):
                            _abort_if_needed(local_guard)
                            if time.monotonic() >= deadline:
                                _log.debug(
                                    "probe playlist read timeout url=%s",
                                    redact_url_for_log(current_url),
                                )
                                response.close()
                                raise TimeoutError("探测读取超时")
                            body.extend(chunk)
                            if len(body) > MAX_PLAYLIST_BYTES:
                                break
                return FetchReply(response.status_code, dict(response.headers), bytes(body), response.url)
        raise ValueError("探测重定向次数超过限制")

    def cancel() -> None:
        cancelled.set()
        try:
            session.close()
        except Exception:
            pass

    fetch.cancel = cancel
    fetch.close = session.close
    fetch._cancel_guard = base_guard
    return fetch


def _reraise_if_cancelled(guard: _CancelGuard, fetch: Fetch) -> None:
    fetch_guard = getattr(fetch, "_cancel_guard", None)
    if isinstance(fetch_guard, _CancelGuard) and fetch_guard.triggered is not None:
        raise fetch_guard.triggered
    if guard.triggered is not None:
        raise guard.triggered
    guard()


def _content_range_total(value: str) -> Optional[int]:
    if "/" not in value:
        return None
    total = value.rsplit("/", 1)[-1].strip()
    return int(total) if total.isdigit() else None


def _size_from_headers(reply: FetchReply) -> Optional[int]:
    if "text/html" in reply.header("Content-Type").lower():
        return None
    total = _content_range_total(reply.header("Content-Range"))
    if total is not None:
        return total
    if reply.status == 200:
        length = reply.header("Content-Length").strip()
        if length.isdigit():
            return int(length)
    return None


def _probe_file(url: str, fetch: Fetch, headers: dict, guard: _CancelGuard) -> ProbeInfo:
    guard()
    try:
        reply = fetch("HEAD", url, headers=headers)
    except Exception:
        _reraise_if_cancelled(guard, fetch)
        return ProbeInfo(failed=True)
    if reply.status >= 400:
        return ProbeInfo(failed=True)
    size = _size_from_headers(reply)
    if size is not None:
        return ProbeInfo(size_bytes=size)
    guard()
    try:
        reply = fetch("GET", url, headers=headers, range_header="bytes=0-0")
    except Exception:
        _reraise_if_cancelled(guard, fetch)
        return ProbeInfo(failed=True)
    if reply.status == 206:
        return ProbeInfo(size_bytes=_content_range_total(reply.header("Content-Range")))
    return ProbeInfo()


def _key_flags(line: str) -> tuple[bool, bool]:
    """(drm, has_key) for one EXT-X-KEY line; AES-128 identity is not DRM."""
    attrs = line.split(":", 1)[1] if ":" in line else ""
    method = _METHOD.search(attrs)
    method = method.group(1).upper() if method else ""
    if method in ("", "NONE"):
        return False, False
    keyformat = _KEYFORMAT.search(attrs)
    keyformat = keyformat.group(1) if keyformat else "identity"
    drm = method.startswith("SAMPLE-AES") or method == "ISO-23001-7" or keyformat != "identity"
    uri = _URI_ATTR.search(attrs)
    if uri and uri.group(1).startswith("skd://"):
        drm = True
    return drm, True


def _parse_playlist(text: str, base_url: str) -> dict:
    """Tolerant m3u8 facts: variants, segments, duration, key flags, endlist."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    variants, segments = [], []
    duration = 0.0
    pending_inf = None
    pending_stream = None
    drm = False
    has_key = False
    endlist = False
    playlist_type = ""
    for line in lines:
        if line.startswith("#EXT-X-STREAM-INF:"):
            pending_stream = line
            continue
        if line.startswith("#EXTINF:"):
            match = _EXTINF.match(line)
            pending_inf = float(match.group(1)) if match else None
            continue
        if line.startswith("#EXT-X-KEY:"):
            key_drm, key_present = _key_flags(line)
            drm = drm or key_drm
            has_key = has_key or key_present
            continue
        if line.startswith("#EXT-X-ENDLIST"):
            endlist = True
            continue
        if line.startswith("#EXT-X-PLAYLIST-TYPE:"):
            playlist_type = line.split(":", 1)[1].strip().upper()
            continue
        if line.startswith("#"):
            continue
        url = urljoin(base_url, line)
        if pending_stream is not None:
            bandwidth = _BANDWIDTH.search(pending_stream)
            resolution = _RESOLUTION.search(pending_stream)
            height = None
            if resolution:
                height = min(int(resolution.group(1)), int(resolution.group(2)))
            variants.append({"url": url, "bandwidth": int(bandwidth.group(1)) if bandwidth else 0,
                             "height": height})
            pending_stream = None
            continue
        if pending_inf is not None:
            duration += pending_inf
            segments.append(url)
            pending_inf = None
    return {"variants": variants, "segments": segments[:MAX_SEGMENTS], "duration": duration,
            "drm": drm, "has_key": has_key, "endlist": endlist, "playlist_type": playlist_type}


def _probe_hls(url: str, fetch: Fetch, headers: dict, guard: _CancelGuard) -> ProbeInfo:
    guard()
    try:
        reply = fetch("GET", url, headers=headers)
    except Exception:
        _reraise_if_cancelled(guard, fetch)
        return ProbeInfo(failed=True)
    if reply.status >= 400 or "text/html" in reply.header("Content-Type").lower():
        return ProbeInfo(failed=True)
    text = reply.body.decode("utf-8", "replace")
    if "#EXTM3U" not in text:
        return ProbeInfo(failed=True)
    facts = _parse_playlist(text, reply.url or url)
    if facts["drm"]:
        return ProbeInfo(drm=True)
    live = not facts["endlist"] and facts["playlist_type"] != "VOD" and bool(facts["segments"])
    height = None
    bandwidth = 0
    if facts["variants"]:
        best = max(facts["variants"], key=lambda v: v["bandwidth"])
        height = best["height"]
        bandwidth = best["bandwidth"]
        guard()
        try:
            sub = fetch("GET", best["url"], headers=headers)
            sub_text = sub.body.decode("utf-8", "replace")
            if sub.status < 400 and "#EXTM3U" in sub_text:
                sub_facts = _parse_playlist(sub_text, sub.url or best["url"])
                if sub_facts["drm"]:
                    return ProbeInfo(drm=True, height=height)
                facts = sub_facts
                live = not facts["endlist"] and facts["playlist_type"] != "VOD" and bool(facts["segments"])
        except Exception:
            _reraise_if_cancelled(guard, fetch)
    duration = facts["duration"] or None
    size = None
    estimated = False
    if bandwidth and duration:
        size = int(bandwidth * duration / 8)
        estimated = True
    elif facts["segments"]:
        guard()
        try:
            first = fetch("GET", facts["segments"][0], headers=headers, range_header="bytes=0-0")
            seg_size = _content_range_total(first.header("Content-Range")) if first.status == 206 else None
            if seg_size:
                size = seg_size * len(facts["segments"])
                estimated = True
        except Exception:
            _reraise_if_cancelled(guard, fetch)
    return ProbeInfo(size_bytes=size, estimated=estimated, duration=duration, height=height, live=live)


def probe(url: str, kind: str, *, fetch: Fetch, headers: Optional[dict] = None,
          check: Optional[Callable] = None) -> ProbeInfo:
    """Size / duration / resolution facts for one candidate; never a transfer verdict."""
    guard = check if isinstance(check, _CancelGuard) else _CancelGuard(check)
    headers = dict(headers or {})
    if kind == "hls":
        return _probe_hls(url, fetch, headers, guard)
    if kind in ("video", "audio", "unknown", ""):
        return _probe_file(url, fetch, headers, guard)
    return ProbeInfo()


def weight(duration: Optional[float], size_bytes: Optional[int]) -> float:
    """Duration first (×1e9), then size — the main feature floats above previews."""
    return (duration or 0.0) * 1e9 + (size_bytes or 0)


def is_preview(duration: Optional[float], size_bytes: Optional[int]) -> bool:
    if duration is not None and duration < PREVIEW_SECONDS:
        return True
    return duration is None and size_bytes is not None and size_bytes < PREVIEW_BYTES


@dataclass(frozen=True)
class RankedItem:
    url: str
    kind: str
    probe: ProbeInfo
    preview: bool
    recommended: bool = False


def rank(items: list[tuple[str, str, ProbeInfo]]) -> tuple[list[RankedItem], list[RankedItem]]:
    """(main, previews) both sorted by weight descending; the top main item is recommended."""
    scored = [RankedItem(url, kind, info, is_preview(info.duration, info.size_bytes))
              for url, kind, info in items if not info.drm]
    main = sorted((i for i in scored if not i.preview), key=lambda i: weight(i.probe.duration, i.probe.size_bytes),
                  reverse=True)
    previews = sorted((i for i in scored if i.preview), key=lambda i: weight(i.probe.duration, i.probe.size_bytes),
                      reverse=True)
    if main:
        main[0] = replace(main[0], recommended=True)
    return main, previews


def probe_candidates(
    candidates,
    *,
    proxy: Optional[str] = None,
    check: Optional[Callable] = None,
    timeout: float = 12.0,
    total_timeout: Optional[float] = None,
):
    """Probe each candidate's size/duration/resolution and return them ranked (weight descending).

    Observation only: a candidate's DRM/live flags are reinforced from the probe, never a transfer
    verdict.  Candidates are returned in main-feature-first order; callers group previews with
    :func:`is_preview`.  Bounded by the candidate list itself and optional overall timeout.
    """
    from dataclasses import replace as _replace
    from .media_discovery import MediaCandidate

    guard = check if isinstance(check, _CancelGuard) else _CancelGuard(check)
    overall_deadline = (
        time.monotonic() + max(0.05, float(total_timeout))
        if total_timeout is not None
        else None
    )

    def _effective_check() -> None:
        guard()
        if overall_deadline is not None and time.monotonic() >= overall_deadline:
            raise TimeoutError("媒体批量探测总超时")

    eff_guard = _CancelGuard(_effective_check)
    try:
        fetch = default_fetcher(proxy=proxy, timeout=timeout, check=eff_guard)
    except TypeError:
        fetch = default_fetcher(proxy=proxy, timeout=timeout)
    probed = []
    try:
        for candidate in candidates:
            eff_guard()
            if not isinstance(candidate, MediaCandidate):
                continue
            if candidate.redacted:
                probed.append(candidate)
                continue
            referer = _origin_referer(candidate.source_url)
            headers = {"Referer": referer} if referer else None
            info = probe(candidate.url, candidate.kind, fetch=fetch, headers=headers, check=eff_guard)
            updates = {}
            if info.size_bytes is not None and candidate.size_bytes is None:
                updates["size_bytes"] = info.size_bytes
            if info.duration is not None and candidate.duration is None:
                updates["duration"] = float(info.duration)
            if info.height is not None and candidate.height is None:
                updates["height"] = info.height
            if info.drm:
                updates["drm"] = True
            if info.live:
                updates["live"] = True
            probed.append(_replace(candidate, **updates) if updates else candidate)
    finally:
        cancel_fn = getattr(fetch, "cancel", None)
        if callable(cancel_fn):
            cancel_fn()
        else:
            close = getattr(fetch, "close", None)
            if callable(close):
                close()
    return tuple(sorted(probed, key=lambda c: weight(c.duration, c.size_bytes), reverse=True))
