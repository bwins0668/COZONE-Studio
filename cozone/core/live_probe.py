"""Bounded, non-decoding availability probes for public HTTP live channels."""
from __future__ import annotations

import atexit
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
import inspect
import re
import socket
import ssl
import threading
import time
from types import SimpleNamespace
from urllib.parse import urljoin, urlsplit

from .aggregation_http import fetch_document
from .live_catalog import (
    LiveChannel,
    PublicHTTPURLError,
    filter_active_category_channels,
    rank_channels_by_health,
    validate_public_http_url,
)
from .live_health import LiveHealth, LiveHealthStatus, LiveHealthStore, classify_live_failure
from .media_transport import _payload_mime

_DEFAULT_FETCH_DOCUMENT = fetch_document
_PROBE_SESSION_LOCK = threading.Lock()
_PROBE_SESSIONS: OrderedDict[str, object] = OrderedDict()
_FAST_MEDIA_PREFIX_BYTES = 8192

MAX_PROBE_CHANNELS = 80
ACTIVE_CATEGORY_PROBE_WORKERS = 8
PROBE_POOL_CONNECTIONS = 24
PROBE_POOL_MAXSIZE = 24
MAX_CACHED_PROBE_SESSIONS = 4
_PLAYLIST_BYTES = 1024 * 1024
_PREFIX_BYTES = 64 * 1024
_ATTRIBUTE = re.compile(r'([A-Za-z0-9_-]+)\s*=\s*(?:"([^"]*)"|([^,\s]+))')
_HLS_TYPES = ("mpegurl", "m3u8", "hls")
_FAILURE_STATUSES = {
    LiveHealthStatus.FAILED,
    LiveHealthStatus.UNSTABLE,
    LiveHealthStatus.RESTRICTED,
    LiveHealthStatus.AUTH_REQUIRED,
}
_TTL = {
    LiveHealthStatus.REACHABLE: 15 * 60,
    LiveHealthStatus.FAILED: 30 * 60,
    LiveHealthStatus.UNSTABLE: 30 * 60,
    LiveHealthStatus.RESTRICTED: 12 * 60 * 60,
    LiveHealthStatus.AUTH_REQUIRED: 12 * 60 * 60,
    LiveHealthStatus.VERIFIED: 10 * 60,
}


@dataclass(frozen=True)
class LiveProbeResult:
    key: str
    status: LiveHealthStatus
    latency_ms: int = 0
    message: str = ""
    resolution: str = ""
    codec: str = ""
    bitrate: int = 0
    checked_at: float = field(default_factory=time.time)

    def to_health(self, previous: LiveHealth | None = None) -> LiveHealth:
        try:
            checked_at = float(self.checked_at)
        except (TypeError, ValueError, OverflowError):
            checked_at = time.time()
        previous_failures = max(0, previous.fail_count) if previous is not None else 0
        fail_count = previous_failures + 1 if self.status in _FAILURE_STATUSES else 0
        verified_at = previous.verified_at if previous is not None else 0
        if self.status == LiveHealthStatus.VERIFIED:
            verified_at = checked_at
        return LiveHealth(
            key=self.key,
            status=self.status,
            checked_at=checked_at,
            expires_at=checked_at + _TTL.get(self.status, 0),
            latency_ms=max(0, int(self.latency_ms or 0)),
            fail_count=fail_count,
            last_error=self.message[:256] if self.status in _FAILURE_STATUSES else "",
            resolution=self.resolution[:64],
            codec=self.codec[:128],
            bitrate=max(0, int(self.bitrate or 0)),
            verified_at=verified_at,
        )


def _abort_probe_socket(sock: object | None) -> None:
    """Immediately interrupt a blocked connect/handshake/read via SHUT_RDWR + close + _real_close."""
    if sock is None:
        return
    inner = getattr(sock, "socket", None)
    if inner is not None and inner is not sock and hasattr(inner, "close"):
        _abort_probe_socket(inner)
    is_ssl = isinstance(sock, ssl.SSLSocket)
    try:
        if is_ssl:
            socket.socket.shutdown(sock, socket.SHUT_RDWR)
        else:
            shutdown = getattr(sock, "shutdown", None)
            if callable(shutdown):
                shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    except Exception:
        pass
    try:
        if not is_ssl:
            close = getattr(sock, "close", None)
            if callable(close):
                close()
    except OSError:
        pass
    except Exception:
        pass
    try:
        if hasattr(sock, "fileno") and sock.fileno() != -1:
            if is_ssl:
                socket.socket._real_close(sock)
            elif hasattr(sock, "_real_close"):
                sock._real_close()
    except OSError:
        pass
    except Exception:
        pass


class ProbeCancelToken:
    """Thread-safe cancellation token with active socket shutdown for probe_channel/probe_channels/probe_active_category."""

    def __init__(self) -> None:
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._sockets: dict[int, object] = {}

    def register_socket(self, sock: object | None) -> bool:
        """Register an in-flight probe socket; if already cancelled, immediately abort it and return False."""
        if sock is None:
            return not self._event.is_set()
        abort_now = False
        with self._lock:
            if self._event.is_set():
                abort_now = True
            else:
                self._sockets[id(sock)] = sock
        if abort_now:
            _abort_probe_socket(sock)
            return False
        return True

    def unregister_socket(self, sock: object | None) -> None:
        """Unregister a finished/released probe socket without closing it."""
        if sock is None:
            return
        with self._lock:
            self._sockets.pop(id(sock), None)

    @property
    def active_socket_count(self) -> int:
        with self._lock:
            return len(self._sockets)

    def cancel(self) -> None:
        """Cancel probes and immediately shutdown(SHUT_RDWR) + close() all registered in-flight sockets."""
        with self._lock:
            self._event.set()
            sockets = list(self._sockets.values())
            self._sockets.clear()
        for sock in sockets:
            _abort_probe_socket(sock)

    def is_set(self) -> bool:
        return self._event.is_set()

    def is_cancelled(self) -> bool:
        return self._event.is_set()

    def wait(self, timeout: float | None = None) -> bool:
        return self._event.wait(timeout)

    def __call__(self) -> bool:
        return self._event.is_set()


class _ProbeCancelUpstreamBridge:
    """Adapt ProbeCancelToken / generic cancel predicates to cinema_proxy._UPSTREAM_CTX socket tracking."""

    def __init__(self, cancel) -> None:
        self._cancel = cancel
        self._has_socket_reg = callable(getattr(cancel, "register_socket", None)) and callable(
            getattr(cancel, "unregister_socket", None)
        )
        self._lock = threading.Lock()
        self._local_socks: dict[int, object] = {}

    def _is_token_or_proxy_cancelled(self, token: str = "") -> bool:
        del token
        return _cancelled(self._cancel)

    def _register_inflight_upstream_socket(self, sock: object | None, token: str = "") -> bool:
        del token
        if _cancelled(self._cancel):
            if sock is not None:
                _abort_probe_socket(sock)
            return False
        if sock is None:
            return True
        if self._has_socket_reg:
            if not self._cancel.register_socket(sock):
                return False
            with self._lock:
                self._local_socks[id(sock)] = sock
        return True

    def _unregister_inflight_upstream_socket(self, sock: object | None, token: str = "") -> None:
        del token
        if sock is None or not self._has_socket_reg:
            return
        with self._lock:
            self._local_socks.pop(id(sock), None)
        try:
            self._cancel.unregister_socket(sock)
        except Exception:
            pass

    def cleanup(self) -> None:
        if not self._has_socket_reg:
            return
        with self._lock:
            remaining = list(self._local_socks.values())
            self._local_socks.clear()
        for sock in remaining:
            try:
                self._cancel.unregister_socket(sock)
            except Exception:
                pass


@dataclass(frozen=True)
class ActiveCategoryProbeReport:
    category: str
    results: tuple[LiveProbeResult, ...]
    ranked_channels: tuple[LiveChannel, ...]
    cancelled: bool = False
    persisted: bool = False
    skipped_ssrf_keys: tuple[str, ...] = ()
    probed_count: int = 0
    reachable_count: int = 0
    failed_count: int = 0


def _cancelled(cancel) -> bool:
    if cancel is None:
        return False
    try:
        if callable(cancel):
            return bool(cancel())
        if hasattr(cancel, "is_set"):
            return bool(cancel.is_set())
        if hasattr(cancel, "is_cancelled"):
            attr = cancel.is_cancelled
            return bool(attr() if callable(attr) else attr)
        if hasattr(cancel, "cancelled"):
            attr = cancel.cancelled
            return bool(attr() if callable(attr) else attr)
        return bool(cancel)
    except Exception:
        return True


def _validate_public_probe_url(
    value,
    *,
    resolve_dns: bool,
    deadline: float | None = None,
) -> tuple[bool, str]:
    try:
        validate_public_http_url(str(value or ""), resolve_dns=resolve_dns, deadline=deadline)
    except PublicHTTPURLError as exc:
        return False, str(exc) or "URL 不是公开地址"
    return True, ""


def _http_url(value) -> bool:
    ok, _err = _validate_public_probe_url(value, resolve_dns=False)
    return ok


def _is_hls_url(url) -> bool:
    try:
        return urlsplit(url).path.lower().endswith(".m3u8")
    except (TypeError, ValueError):
        return False


def _looks_like_html(body: bytes, content_type="") -> bool:
    mime = str(content_type or "").split(";", 1)[0].strip().casefold()
    if mime in {"text/html", "application/xhtml+xml"}:
        return True
    prefix = body[:512].lstrip(b"\xef\xbb\xbf\x00\t\r\n ").lower()
    return prefix.startswith((b"<!doctype html", b"<html", b"<head", b"<body"))


def close_probe_sessions() -> None:
    """Close and clear all cached bounded HTTP probe connection pools."""
    with _PROBE_SESSION_LOCK:
        sessions = list(_PROBE_SESSIONS.values())
        _PROBE_SESSIONS.clear()
    for sess in sessions:
        try:
            sess.close()
        except Exception:
            pass


atexit.register(close_probe_sessions)


def _probe_session(proxy: str | None = None):
    """Return a shared, bounded urllib3 connection-pooled session for ``proxy``."""
    cache_key = str(proxy or "").strip()
    with _PROBE_SESSION_LOCK:
        cached = _PROBE_SESSIONS.get(cache_key)
        if cached is not None:
            _PROBE_SESSIONS.move_to_end(cache_key)
            return cached

    from .cinema_proxy import (
        _PublicHTTPAdapter,
        _PublicProxiedSession,
        _PublicSession,
        _TrackedHTTPAdapter,
    )

    if cache_key:
        created = _PublicProxiedSession(cache_key)
        adapter = _TrackedHTTPAdapter(
            pool_connections=PROBE_POOL_CONNECTIONS,
            pool_maxsize=PROBE_POOL_MAXSIZE,
            pool_block=True,
        )
    else:
        created = _PublicSession()
        adapter = _PublicHTTPAdapter(
            pool_connections=PROBE_POOL_CONNECTIONS,
            pool_maxsize=PROBE_POOL_MAXSIZE,
            pool_block=True,
        )
    created.trust_env = False
    created.mount("http://", adapter)
    created.mount("https://", adapter)

    evicted: list[object] = []
    with _PROBE_SESSION_LOCK:
        existing = _PROBE_SESSIONS.get(cache_key)
        if existing is not None:
            _PROBE_SESSIONS.move_to_end(cache_key)
            evicted.append(created)
            sess = existing
        else:
            _PROBE_SESSIONS[cache_key] = created
            while len(_PROBE_SESSIONS) > MAX_CACHED_PROBE_SESSIONS:
                _old_key, old_sess = _PROBE_SESSIONS.popitem(last=False)
                evicted.append(old_sess)
            sess = created
    for old_sess in evicted:
        try:
            old_sess.close()
        except Exception:
            pass
    return sess


def _extract_response_socket(resp: object) -> object | None:
    """Return the active socket backing a streaming requests/urllib3 response (even under Connection: close)."""
    raw = getattr(resp, "raw", None)
    if raw is None:
        return None
    fp = getattr(raw, "_fp", None)
    if fp is not None:
        inner_fp = getattr(fp, "fp", None)
        if inner_fp is not None:
            raw_io = getattr(inner_fp, "raw", None)
            sock = getattr(raw_io, "_sock", None)
            if sock is not None:
                return sock
            sock = getattr(inner_fp, "_sock", None)
            if sock is not None:
                return sock
    conn = getattr(raw, "_connection", None)
    if conn is not None:
        sock = getattr(conn, "sock", None)
        if sock is not None:
            return sock
    return None


def _fast_public_probe_fetch(
    url, *, referer="", user_agent="", cancel=None, timeout=3.0, max_bytes=65536, proxy=None, deadline=None,
):
    if _cancelled(cancel):
        raise _ProbeCancelled
    sess = _probe_session(proxy)
    hdrs = {"User-Agent": user_agent or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) COZONE/0.81"}
    if referer:
        hdrs["Referer"] = referer
    # v0.81 fast-fail budget: connect <=1.8s, read <=2.5s, plus a hard per-channel wall-clock
    # deadline so multi-hop redirect chains and slow-drip bodies can never drag the batch.
    if deadline is None:
        deadline = time.monotonic() + max(2.5, float(timeout) + 1.5)
    conn_to = max(0.8, min(1.8, float(timeout) * 0.6))
    read_to = max(1.2, min(2.5, float(timeout)))
    from .cinema_proxy import _EGRESS_DEADLINE, _UPSTREAM_CTX

    prev_deadline = getattr(_EGRESS_DEADLINE, "value", None)
    prev_proxy = getattr(_UPSTREAM_CTX, "proxy", None)
    prev_token = getattr(_UPSTREAM_CTX, "token", "")
    cancel_bridge = _ProbeCancelUpstreamBridge(cancel) if cancel is not None else None
    _EGRESS_DEADLINE.value = deadline
    if cancel_bridge is not None:
        _UPSTREAM_CTX.proxy = cancel_bridge
        _UPSTREAM_CTX.token = ""
    current = url
    resp = None
    try:
        for _hop in range(5):
            if _cancelled(cancel):
                raise _ProbeCancelled
            remaining = deadline - time.monotonic()
            if remaining < 0.4:
                if resp is not None:
                    resp.close()
                raise TimeoutError("探活预算耗尽")
            try:
                resp = sess.get(
                    current, headers=hdrs,
                    timeout=(min(conn_to, remaining), min(read_to, remaining)),
                    stream=True, allow_redirects=False,
                )
            except Exception:
                if _cancelled(cancel):
                    raise _ProbeCancelled from None
                raise
            if resp.status_code in (301, 302, 303, 307, 308):
                location = resp.headers.get("Location") or ""
                resp.close()
                resp = None
                if not location:
                    raise TimeoutError("重定向缺少 Location")
                current = urljoin(current, location)
                if _cancelled(cancel):
                    raise _ProbeCancelled
                continue
            break
        if resp is None:
            raise TimeoutError("重定向次数过多")
        resp_sock = _extract_response_socket(resp)
        if cancel_bridge is not None and resp_sock is not None:
            if not cancel_bridge._register_inflight_upstream_socket(resp_sock):
                try:
                    resp.close()
                except Exception:
                    pass
                raise _ProbeCancelled
        try:
            ctype = str(resp.headers.get("Content-Type") or "")
            final_url = str(resp.url or current)
            is_binary = _payload_mime(ctype) and not (_is_hls_url(final_url) or _is_hls_url(current))
            limit = min(max_bytes, _FAST_MEDIA_PREFIX_BYTES if is_binary else _PLAYLIST_BYTES)
            buf = bytearray()
            truncated = False
            try:
                for chunk in resp.iter_content(chunk_size=4096):
                    if _cancelled(cancel):
                        raise _ProbeCancelled
                    if time.monotonic() > deadline:
                        raise TimeoutError("探活预算耗尽")
                    if not chunk:
                        continue
                    need = limit - len(buf)
                    if len(chunk) >= need:
                        buf.extend(chunk[:need])
                        truncated = is_binary or len(chunk) > need
                        break
                    buf.extend(chunk)
            except _ProbeCancelled:
                raise
            except Exception:
                if _cancelled(cancel):
                    raise _ProbeCancelled from None
                raise
            return SimpleNamespace(
                status=int(resp.status_code),
                url=final_url,
                content_type=ctype,
                body=bytes(buf),
                body_truncated=truncated or is_binary,
            )
        finally:
            try:
                resp.close()
            except Exception:
                pass
            if cancel_bridge is not None and resp_sock is not None:
                cancel_bridge._unregister_inflight_upstream_socket(resp_sock)
    finally:
        if cancel_bridge is not None:
            cancel_bridge.cleanup()
        _UPSTREAM_CTX.proxy = prev_proxy
        _UPSTREAM_CTX.token = prev_token
        _EGRESS_DEADLINE.value = prev_deadline


def _request(url, channel, *, timeout, cancel, max_bytes, proxy=None, deadline=None):
    if fetch_document is _DEFAULT_FETCH_DOCUMENT:
        return _fast_public_probe_fetch(
            url,
            referer=getattr(channel, "referrer", ""),
            user_agent=getattr(channel, "user_agent", ""),
            cancel=cancel,
            timeout=timeout,
            max_bytes=max_bytes,
            proxy=proxy,
            deadline=deadline,
        )
    try:
        return fetch_document(
            url,
            referer=getattr(channel, "referrer", ""),
            user_agent=getattr(channel, "user_agent", ""),
            cancel=cancel,
            timeout=timeout,
            max_bytes=max_bytes,
            io_timeout=max(0.1, min(20.0, timeout)),
            binary_prefix=True,
        )
    except TypeError:
        return fetch_document(
            url,
            referer=getattr(channel, "referrer", ""),
            user_agent=getattr(channel, "user_agent", ""),
            cancel=cancel,
            timeout=timeout,
            max_bytes=max_bytes,
            io_timeout=max(0.1, min(20.0, timeout)),
        )


def _response_status(response) -> int:
    try:
        return int(getattr(response, "status", 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def _response_body(response) -> bytes:
    body = getattr(response, "body", b"") or b""
    return body if isinstance(body, bytes) else bytes(body)


def _media_content_type(value) -> bool:
    return _payload_mime(value)


def _looks_like_text(body: bytes) -> bool:
    sample = body[:4096]
    if not sample:
        return False
    try:
        if sample.startswith((b"\xff\xfe", b"\xfe\xff")):
            text = sample.decode("utf-16")
        else:
            text = sample.decode("utf-8-sig")
    except UnicodeDecodeError:
        return False
    return all(char.isprintable() or char.isspace() for char in text)


def _valid_ts_packet(packet: bytes) -> bool:
    if len(packet) != 188 or packet[0] != 0x47:
        return False
    # Reject transport errors, scrambled payloads and the reserved adaptation mode.
    if packet[1] & 0x80 or packet[3] & 0xC0:
        return False
    adaptation = (packet[3] >> 4) & 0x03
    if adaptation == 0:
        return False
    offset = 4
    if adaptation & 0x02:
        length = packet[offset]
        offset += length + 1
        if length > 183 or offset > 188:
            return False
    return not (adaptation & 0x01) or offset < 188


def _looks_like_mpeg_ts(sample: bytes) -> bool:
    if not sample or _looks_like_text(sample):
        return False
    # Standard 188-byte TS, 192-byte M2TS (4-byte timestamp + 188-byte TS), and 204-byte FEC TS.
    for offset, packet_size in ((0, 188), (4, 192), (0, 204)):
        if len(sample) < offset + packet_size + 188:
            continue
        count = 1 + (len(sample) - offset - 188) // packet_size
        if all(_valid_ts_packet(sample[start:start + 188])
               for start in range(offset, offset + count * packet_size, packet_size)):
            return True
    return False


def _looks_like_mp4(sample: bytes) -> bool:
    if len(sample) < 8:
        return False
    size = int.from_bytes(sample[:4], "big")
    header = 8
    if size == 1:
        if len(sample) < 16:
            return False
        size = int.from_bytes(sample[8:16], "big")
        header = 16
    elif size == 0:
        size = len(sample)
    kind = sample[4:8]
    if kind not in {b"ftyp", b"styp", b"moov", b"moof", b"sidx", b"emsg", b"mdat", b"free", b"skip", b"wide"}:
        return False
    if size < header:
        return False
    if kind in {b"ftyp", b"styp"}:
        if size < header + 8 or size > len(sample) or (size - header - 8) % 4:
            return False
        return all(32 <= byte <= 126 for byte in sample[header:header + 4])
    # Media data may legitimately extend beyond the bounded prefix. Structural
    # container/index boxes must be complete within it.
    return kind == b"mdat" or size <= len(sample)


def _ebml_size(sample: bytes, offset: int):
    if offset >= len(sample):
        return None
    first = sample[offset]
    for width in range(1, 9):
        marker = 1 << (8 - width)
        if first & marker:
            if offset + width > len(sample):
                return None
            value = first & (marker - 1)
            for byte in sample[offset + 1:offset + width]:
                value = (value << 8) | byte
            if value == (1 << (7 * width)) - 1:  # unknown-sized EBML header
                return None
            return value, offset + width
    return None


def _looks_like_ebml(sample: bytes) -> bool:
    if not sample.startswith(b"\x1aE\xdf\xa3"):
        return False
    sized = _ebml_size(sample, 4)
    if sized is None:
        return False
    size, offset = sized
    end = offset + size
    if size < 8 or end > len(sample):
        return False
    header = sample[offset:end]
    return b"webm" in header or b"matroska" in header


def _looks_like_ogg(sample: bytes) -> bool:
    if len(sample) < 27 or not sample.startswith(b"OggS"):
        return False
    flags, segments = sample[5], sample[26]
    if sample[4] != 0 or flags & ~0x07 or not flags & 0x02 or not segments:
        return False
    if int.from_bytes(sample[6:14], "big") != 0 or len(sample) < 27 + segments:
        return False
    page_size = 27 + segments + sum(sample[27:27 + segments])
    return page_size <= len(sample) or (len(sample) >= 4096 and page_size <= 65307)


def _looks_like_flac(sample: bytes) -> bool:
    if len(sample) < 42 or not sample.startswith(b"fLaC"):
        return False
    # The first metadata block must be STREAMINFO and its fixed payload is 34 bytes.
    return sample[4] & 0x7F == 0 and int.from_bytes(sample[5:8], "big") == 34


def _looks_like_adts(sample: bytes) -> bool:
    if len(sample) < 7 or sample[0] != 0xFF or sample[1] & 0xF6 != 0xF0:
        return False
    if (sample[2] >> 2) & 0x0F >= 13:
        return False
    length = ((sample[3] & 0x03) << 11) | (sample[4] << 3) | (sample[5] >> 5)
    channels = ((sample[2] & 0x01) << 2) | (sample[3] >> 6)
    return 7 <= length <= len(sample) and channels != 0


def _mpeg_frame_length(sample: bytes) -> int:
    if len(sample) < 4 or sample[0] != 0xFF or sample[1] & 0xE0 != 0xE0:
        return 0
    version, layer_code = (sample[1] >> 3) & 0x03, (sample[1] >> 1) & 0x03
    bitrate_index, rate_index = sample[2] >> 4, (sample[2] >> 2) & 0x03
    if version == 1 or layer_code == 0 or bitrate_index in {0, 15} or rate_index == 3:
        return 0
    layer = 4 - layer_code
    if version == 3:
        bitrates = {
            1: (32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448),
            2: (32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384),
            3: (32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320),
        }[layer]
        rate = (44100, 48000, 32000)[rate_index]
    else:
        bitrates = ((32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256)
                    if layer == 1 else
                    (8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160))
        rate = (22050, 24000, 16000)[rate_index] // (2 if version == 0 else 1)
    bitrate = bitrates[bitrate_index - 1] * 1000
    padding = (sample[2] >> 1) & 0x01
    if layer == 1:
        return (12 * bitrate // rate + padding) * 4
    return ((72 if layer == 3 and version != 3 else 144) * bitrate // rate) + padding


def _looks_like_midstream_mpeg_or_adts(sample: bytes) -> bool:
    """Detect mid-frame Icecast/Shoutcast MP3 or ADTS AAC joins by requiring 2 consecutive valid frames."""
    n = len(sample)
    if n < 128:
        return False
    # Scan up to 2048 bytes (covers largest MP3 320kbps frame ~1045 bytes + slack)
    scan_end = min(n - 8, 2048)
    idx = 0
    while idx < scan_end:
        pos = sample.find(b"\xff", idx, scan_end)
        if pos < 0:
            break
        b1 = sample[pos + 1]
        # Two consecutive valid ADTS AAC frames
        if (b1 & 0xF6) == 0xF0 and pos + 7 <= n:
            if ((sample[pos + 2] >> 2) & 0x0F) < 13:
                channels = ((sample[pos + 2] & 0x01) << 2) | (sample[pos + 3] >> 6)
                flen = ((sample[pos + 3] & 0x03) << 11) | (sample[pos + 4] << 3) | (sample[pos + 5] >> 5)
                if channels != 0 and 7 <= flen <= 2048 and pos + flen + 7 <= n:
                    if _looks_like_adts(sample[pos + flen:]):
                        return True
        # Two consecutive valid MPEG audio frames (MP3/MP2)
        if (b1 & 0xE0) == 0xE0:
            flen = _mpeg_frame_length(sample[pos:])
            if 24 <= flen <= 2048 and pos + flen + 4 <= n:
                if _mpeg_frame_length(sample[pos + flen:]) >= 24:
                    return True
        idx = pos + 1
    return False


def _looks_like_radio_playlist(body: bytes, content_type: str = "") -> bool:
    """Recognize Shoutcast .pls ([playlist]) and plain non-HLS .m3u radio playlists."""
    if not body or _looks_like_html(body, content_type):
        return False
    sample = body[:4096]
    try:
        text = sample.decode("utf-8-sig", errors="ignore").strip()
    except Exception:
        return False
    if not text or text.startswith("<"):
        return False
    low = text.lower()
    if low.startswith("[playlist]"):
        return any(
            ln.strip().lower().startswith("file") and ("http://" in ln.lower() or "https://" in ln.lower())
            for ln in text.splitlines()
        )
    ct = (content_type or "").lower()
    if "mpegurl" in ct or "scpls" in ct or "audio/x-m3u" in ct:
        return any(
            ln.strip().lower().startswith(("http://", "https://"))
            for ln in text.splitlines()
        )
    return False


def _looks_like_audio(sample: bytes) -> bool:
    if sample.startswith(b"ID3"):
        if len(sample) < 10 or sample[3] not in {2, 3, 4} or any(byte & 0x80 for byte in sample[6:10]):
            return False
        return True  # the tag may legitimately extend beyond the bounded prefix
    if _looks_like_adts(sample):
        return True
    frame_length = _mpeg_frame_length(sample)
    if frame_length:
        return True
    if _looks_like_midstream_mpeg_or_adts(sample):
        return True
    if len(sample) < 12 or not sample.startswith(b"RIFF") or sample[8:12] != b"WAVE":
        return False
    declared = int.from_bytes(sample[4:8], "little")
    if declared < 4:
        return False
    limit, offset = min(len(sample), declared + 8), 12
    while offset + 8 <= limit:
        size = int.from_bytes(sample[offset + 4:offset + 8], "little")
        start = offset + 8
        if sample[offset:offset + 4] == b"fmt ":
            if size < 16 or start + size > limit:
                return False
            audio_format = int.from_bytes(sample[start:start + 2], "little")
            channels = int.from_bytes(sample[start + 2:start + 4], "little")
            rate = int.from_bytes(sample[start + 4:start + 8], "little")
            alignment = int.from_bytes(sample[start + 12:start + 14], "little")
            bits = int.from_bytes(sample[start + 14:start + 16], "little")
            return audio_format in {1, 3, 6} and bool(channels and rate and alignment and bits)
        offset = start + size + (size & 1)
    return False


def _looks_like_flv(sample: bytes) -> bool:
    if len(sample) < 13 or sample[:4] != b"FLV\x01":
        return False
    return (sample[4] & 0xFA) == 0 and int.from_bytes(sample[5:9], "big") == 9


def _looks_like_media(body: bytes) -> bool:
    sample = body[:4096]
    if not sample or _looks_like_text(sample):
        return False
    return (
        _looks_like_mpeg_ts(sample)
        or _looks_like_flv(sample)
        or _looks_like_mp4(sample)
        or _looks_like_ebml(sample)
        or _looks_like_ogg(sample)
        or _looks_like_flac(sample)
        or _looks_like_audio(sample)
    )


def _valid_payload(response) -> tuple[bool, str]:
    body = _response_body(response)
    content_type = str(getattr(response, "content_type", "") or "")
    truncated = bool(getattr(response, "body_truncated", False))
    if _looks_like_html(body, content_type):
        return False, "返回了 HTML 页面而非直播流"
    if not body:
        return False, "直播流媒体前缀为空" if truncated else "直播流媒体响应为空"
    if _looks_like_media(body):
        return True, ""
    if _looks_like_radio_playlist(body, content_type):
        return True, ""
    if _media_content_type(content_type):
        return False, "直播流媒体前缀结构无效"
    return False, "返回内容不是可识别的媒体数据"


def _decode_playlist(response) -> str:
    body = _response_body(response)
    try:
        return body.decode("utf-8-sig")
    except UnicodeDecodeError:
        return body.decode("gb18030", errors="replace")


def _attributes(line: str) -> dict[str, str]:
    return {
        match.group(1).upper(): match.group(2) if match.group(2) is not None else match.group(3)
        for match in _ATTRIBUTE.finditer(line)
    }


def _parse_bps(value: str | None) -> int:
    if not value:
        return 0
    text = str(value).strip().rstrip(",")
    if not text:
        return 0
    try:
        return max(0, int(float(text)))
    except (TypeError, ValueError, OverflowError):
        return 0


def _master_media_uri(text: str) -> tuple[str, str, str, int]:
    """Pick the highest advertised variant, preserving source order for ties.

    Reliably extracts RESOLUTION, CODECS, and BANDWIDTH / AVERAGE-BANDWIDTH (int bps).
    """
    candidates = []
    pending = None
    fallback = ""
    has_master = False
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            upper = line.upper()
            if upper.startswith("#EXT-X-STREAM-INF:"):
                has_master = True
                attr_body = line.split(":", 1)[1] if ":" in line else ""
                attrs = _attributes(attr_body)
                raw_res = attrs.get("RESOLUTION", "").strip()[:64]
                match = re.fullmatch(r"(\d+)\s*[xX]\s*(\d+)", raw_res)
                if match:
                    width, height = int(match.group(1)), int(match.group(2))
                    resolution = f"{width}x{height}"
                else:
                    height = 0
                    resolution = raw_res
                bitrate = _parse_bps(attrs.get("BANDWIDTH")) or _parse_bps(attrs.get("AVERAGE-BANDWIDTH"))
                codecs = attrs.get("CODECS", "").strip()[:128]
                pending = (height, resolution, codecs, bitrate)
            elif upper.startswith("#EXT-X-MEDIA:"):
                has_master = True
            continue
        if pending is not None:
            candidates.append((line, *pending))
            pending = None
        elif not fallback:
            fallback = line
    if not candidates:
        return (fallback, "", "", 0) if has_master and fallback else ("", "", "", 0)
    selected = max(candidates, key=lambda item: (item[1], item[4]))
    return selected[0], selected[2], selected[3], selected[4]


def _media_segment_uri(text: str) -> str:
    pending = False
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw.strip()
        if not line:
            continue
        if line.upper().startswith("#EXTINF:"):
            pending = True
            continue
        if line.startswith("#"):
            continue
        if pending:
            return line
    return ""


def _hls_probe(channel, url, response, *, timeout, cancel, proxy=None, deadline=None, resolve_dns: bool = False):
    text = _decode_playlist(response)
    if not text.lstrip().startswith("#EXTM3U"):
        return LiveHealthStatus.FAILED, "HLS 清单无效", "", "", 0
    base = getattr(response, "url", "") or url
    media_uri, resolution, codec, bitrate = _master_media_uri(text)
    if media_uri:
        if _cancelled(cancel):
            return LiveHealthStatus.FAILED, "已取消检测", "", "", 0
        media_url = urljoin(base, media_uri)
        ok_media, media_err = _validate_public_probe_url(media_url, resolve_dns=resolve_dns, deadline=deadline)
        if not ok_media:
            return LiveHealthStatus.FAILED, media_err or "HLS 子清单地址无效", "", "", 0
        media_response = _request(media_url, channel, timeout=timeout, cancel=cancel, max_bytes=_PLAYLIST_BYTES, proxy=proxy, deadline=deadline)
        if _cancelled(cancel):
            return LiveHealthStatus.FAILED, "已取消检测", "", "", 0
        if _response_status(media_response) != 200:
            status, message = classify_live_failure(_response_status(media_response))
            return status, message, "", "", 0
        if _looks_like_html(_response_body(media_response), getattr(media_response, "content_type", "")):
            return LiveHealthStatus.FAILED, "HLS 子清单返回了 HTML 页面", "", "", 0
        text = _decode_playlist(media_response)
        if not text.lstrip().startswith("#EXTM3U"):
            return LiveHealthStatus.FAILED, "HLS 子清单无效", "", "", 0
        base = getattr(media_response, "url", "") or media_url
    segment_uri = _media_segment_uri(text)
    if not segment_uri:
        return LiveHealthStatus.FAILED, "HLS 清单中没有分片", "", "", 0
    if _cancelled(cancel):
        return LiveHealthStatus.FAILED, "已取消检测", resolution, codec, bitrate
    segment_url = urljoin(base, segment_uri)
    ok_seg, seg_err = _validate_public_probe_url(segment_url, resolve_dns=resolve_dns, deadline=deadline)
    if not ok_seg:
        return LiveHealthStatus.FAILED, seg_err or "HLS 分片地址无效", resolution, codec, bitrate
    segment_response = _request(segment_url, channel, timeout=timeout, cancel=cancel, max_bytes=_PREFIX_BYTES, proxy=proxy, deadline=deadline)
    if _cancelled(cancel):
        return LiveHealthStatus.FAILED, "已取消检测", resolution, codec, bitrate
    if _response_status(segment_response) != 200:
        status, message = classify_live_failure(_response_status(segment_response))
        return status, message, resolution, codec, bitrate
    valid, message = _valid_payload(segment_response)
    if not valid:
        return LiveHealthStatus.FAILED, message, resolution, codec, bitrate
    return LiveHealthStatus.REACHABLE, "", resolution, codec, bitrate


def _probe_channel(
    channel: LiveChannel,
    *,
    timeout: float,
    cancel,
    proxy=None,
    resolve_dns: bool = False,
) -> LiveProbeResult:
    started = time.monotonic()
    # One hard wall-clock budget shared by the whole master -> variant -> segment chain.
    deadline = started + max(2.5, float(timeout) + 1.5)
    key = str(getattr(channel, "key", "") or "")

    def result(status, message="", resolution="", codec="", bitrate=0, *, measured: bool = True):
        return LiveProbeResult(
            key=key,
            status=status,
            latency_ms=max(1, int((time.monotonic() - started) * 1000)) if measured else 0,
            message=message,
            resolution=resolution,
            codec=codec,
            bitrate=bitrate,
        )

    if _cancelled(cancel):
        return result(LiveHealthStatus.FAILED, "已取消检测", measured=False)
    source_type = str(getattr(channel, "source_type", "") or "").casefold()
    availability = str(getattr(channel, "availability", "") or "").casefold()
    if (
        getattr(channel, "auth_required", False) or source_type in {"auth_required", "needs_auth"}
        or availability in {"needs_auth", "auth_required"}
    ):
        return result(LiveHealthStatus.AUTH_REQUIRED, "需要登录或鉴权", measured=False)
    if (
        getattr(channel, "premium", False) or source_type in {"protected", "premium"}
        or availability in {"protected", "premium"}
    ):
        return result(LiveHealthStatus.RESTRICTED, "内容受会员或权限限制", measured=False)
    url = str(getattr(channel, "url", "") or "")
    ok_url, url_err = _validate_public_probe_url(url, resolve_dns=resolve_dns, deadline=deadline)
    if not ok_url:
        return result(LiveHealthStatus.FAILED, url_err or "URL 不是公开地址", measured=False)
    response = _request(url, channel, timeout=timeout, cancel=cancel, max_bytes=_PLAYLIST_BYTES, proxy=proxy, deadline=deadline)
    if _cancelled(cancel):
        return result(LiveHealthStatus.FAILED, "已取消检测", measured=False)
    status = _response_status(response)
    if status != 200:
        failure, message = classify_live_failure(status)
        return result(failure, message)
    content_type = str(getattr(response, "content_type", "") or "").casefold()
    body = _response_body(response)
    final_url = str(getattr(response, "url", "") or url)
    hls = (
        str(getattr(channel, "source_type", "") or "").casefold() == "hls"
        or _is_hls_url(url)
        or _is_hls_url(final_url)
        or any(item in content_type for item in _HLS_TYPES)
        or body.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"#EXTM3U")
    )
    if hls:
        return result(
            *_hls_probe(
                channel,
                url,
                response,
                timeout=timeout,
                cancel=cancel,
                proxy=proxy,
                deadline=deadline,
                resolve_dns=resolve_dns,
            )
        )
    valid, message = _valid_payload(response)
    if not valid:
        return result(LiveHealthStatus.FAILED, message)
    return result(LiveHealthStatus.REACHABLE)


def probe_channel(
    channel: LiveChannel,
    *,
    timeout: float = 3.0,
    cancel=None,
    proxy=None,
    resolve_dns: bool | None = None,
) -> LiveProbeResult:
    """Probe headers and a bounded prefix; success never claims media decoding."""
    started = time.monotonic()
    key = str(getattr(channel, "key", "") or "")
    eff_resolve_dns = (fetch_document is _DEFAULT_FETCH_DOCUMENT) if resolve_dns is None else bool(resolve_dns)
    try:
        timeout = float(timeout)
        if not 0.1 <= timeout <= 120:
            timeout = 3.0
        if _cancelled(cancel):
            raise _ProbeCancelled
        return _probe_channel(
            channel,
            timeout=timeout,
            cancel=cancel,
            proxy=proxy,
            resolve_dns=eff_resolve_dns,
        )
    except _ProbeCancelled:
        status, message = LiveHealthStatus.FAILED, "已取消检测"
    except Exception as error:
        if _cancelled(cancel):
            status, message = LiveHealthStatus.FAILED, "已取消检测"
        else:
            status, message = classify_live_failure(error=error)
    return LiveProbeResult(
        key=key,
        status=status,
        latency_ms=0 if _cancelled(cancel) else max(1, int((time.monotonic() - started) * 1000)),
        message=message,
    )


class _ProbeCancelled(Exception):
    pass


def probe_channels(
    channels,
    *,
    concurrency: int = 16,
    timeout: float = 3.0,
    cancel=None,
    on_result=None,
    proxy=None,
    health_store: LiveHealthStore | None = None,
) -> tuple[LiveProbeResult, ...]:
    """Probe in input order, with one in-flight request chain per hostname.

    v0.81: 16~20 parallel workers with a ~3s fast-fail budget so the first usable
    channels surface within 1~2 seconds instead of waiting for the whole batch.
    """
    values = tuple(channels)
    if not values:
        return ()
    max_workers = 24 if fetch_document is _DEFAULT_FETCH_DOCUMENT else 3
    try:
        workers = max(1, min(max_workers, int(concurrency)))
    except (TypeError, ValueError, OverflowError):
        workers = max_workers
    domain_locks: dict[str, threading.Semaphore] = {}
    locks_guard = threading.Lock()
    # Fast path allows a few parallel probes per host; the legacy fetch_document path
    # keeps its strict one-chain-per-host contract.
    host_permits = 3 if fetch_document is _DEFAULT_FETCH_DOCUMENT else 1

    def domain_lock(url):
        try:
            host = (urlsplit(str(getattr(url, "url", ""))).hostname or "").casefold()
        except (TypeError, ValueError):
            host = ""
        with locks_guard:
            return domain_locks.setdefault(host, threading.Semaphore(host_permits))

    def run(channel):
        lock = domain_lock(channel)
        while not lock.acquire(timeout=0.05):
            if _cancelled(cancel):
                break
        else:
            try:
                return probe_channel(channel, timeout=timeout, cancel=cancel, proxy=proxy)
            finally:
                lock.release()
        return LiveProbeResult(
            key=str(getattr(channel, "key", "") or ""),
            status=LiveHealthStatus.FAILED,
            message="已取消检测",
        )

    def notify(result):
        if on_result is None:
            return
        try:
            on_result(result)
        except Exception:
            # A UI callback must not break batch bookkeeping or worker cleanup.
            pass

    def task(channel):
        try:
            result = run(channel)
        except Exception as error:
            status, message = classify_live_failure(error=error)
            result = LiveProbeResult(str(getattr(channel, "key", "") or ""), status, message=message)
        notify(result)
        return result

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="live-probe") as executor:
        results = tuple(executor.map(task, values))
    if health_store is not None and results and not _cancelled(cancel):
        if hasattr(health_store, "apply_probe_results"):
            health_store.apply_probe_results(results, flush_immediately=True)
        else:
            existing = health_store.all()
            health_store.update_many(res.to_health(existing.get(res.key)) for res in results if res.key)
    return results


def _build_probe_invoker(probe_fn):
    sig = inspect.signature(probe_fn)
    params = sig.parameters
    accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    allowed = set(params.keys())

    def _invoke(channel, *, timeout: float, cancel, proxy, resolve_dns: bool) -> LiveProbeResult:
        kwargs: dict = {}
        all_kw = {
            "timeout": timeout,
            "cancel": cancel,
            "proxy": proxy,
            "resolve_dns": resolve_dns,
        }
        if accepts_var_kw:
            kwargs = all_kw
        else:
            for name, val in all_kw.items():
                if name in allowed:
                    kwargs[name] = val
        return probe_fn(channel, **kwargs)

    return _invoke


def probe_active_category(
    channels,
    *,
    category: str = "",
    max_workers: int = ACTIVE_CATEGORY_PROBE_WORKERS,
    timeout: float = 3.0,
    cancel=None,
    on_result=None,
    proxy: str | None = None,
    health_store: LiveHealthStore | None = None,
    resolve_dns: bool = True,
    max_channels: int = MAX_PROBE_CHANNELS,
    per_host_limit: int | None = None,
    persist_partial_on_cancel: bool = False,
    now: float | None = None,
    probe_fn=None,
) -> ActiveCategoryProbeReport:
    """Concurrently probe active-category channels with a bounded <=8-worker pool, strict SSRF check & atomic save.

    - Strictly caps concurrency to ``1 <= workers <= ACTIVE_CATEGORY_PROBE_WORKERS (8)``.
    - Enforces public-IP SSRF validation on every channel URL before any probe or socket work.
    - Supports cancellation via :class:`ProbeCancelToken`, :class:`threading.Event`, or callable.
    - Atomically persists completed health state to *health_store* (temp file + ``os.replace``).
    - Returns ``ranked_channels`` with fastest live streams/mirrors floated up and unreachable ones demoted.
    """
    cat_label = str(category or "").strip()
    category_channels = filter_active_category_channels(channels, category=cat_label, direct_only=True)
    effective_now = time.time() if now is None else float(now)
    if not category_channels:
        return ActiveCategoryProbeReport(
            category=cat_label,
            results=(),
            ranked_channels=(),
            cancelled=_cancelled(cancel),
            persisted=False,
        )

    try:
        cap = max(1, min(MAX_PROBE_CHANNELS, int(max_channels)))
    except (TypeError, ValueError, OverflowError):
        cap = MAX_PROBE_CHANNELS
    targets = category_channels[:cap]

    try:
        workers = max(1, min(ACTIVE_CATEGORY_PROBE_WORKERS, int(max_workers)))
    except (TypeError, ValueError, OverflowError):
        workers = ACTIVE_CATEGORY_PROBE_WORKERS
    workers = min(workers, len(targets))

    try:
        eff_timeout = float(timeout)
        if not 0.1 <= eff_timeout <= 120.0:
            eff_timeout = 3.0
    except (TypeError, ValueError, OverflowError):
        eff_timeout = 3.0

    if _cancelled(cancel):
        ranked = rank_channels_by_health(category_channels, health_store=health_store, now=effective_now)
        return ActiveCategoryProbeReport(
            category=cat_label,
            results=(),
            ranked_channels=ranked,
            cancelled=True,
            persisted=False,
        )

    host_limit: int | None = None
    if per_host_limit is not None:
        try:
            host_limit = max(1, min(ACTIVE_CATEGORY_PROBE_WORKERS, int(per_host_limit)))
        except (TypeError, ValueError, OverflowError):
            host_limit = None

    host_locks: dict[str, threading.Semaphore] = {}
    host_locks_guard = threading.Lock()
    work_iter = iter(enumerate(targets))
    iter_lock = threading.Lock()
    results_by_idx: dict[int, LiveProbeResult] = {}
    skipped_ssrf: list[tuple[int, str]] = []
    results_lock = threading.Lock()
    invoker = _build_probe_invoker(probe_fn) if probe_fn is not None else None

    def _host_sem(channel: LiveChannel) -> threading.Semaphore | None:
        if host_limit is None:
            return None
        try:
            host = (urlsplit(str(getattr(channel, "url", ""))).hostname or "").casefold()
        except (TypeError, ValueError):
            host = ""
        with host_locks_guard:
            return host_locks.setdefault(host, threading.Semaphore(host_limit))

    def _notify(res: LiveProbeResult) -> None:
        if on_result is None:
            return
        try:
            on_result(res)
        except Exception:
            pass

    def _probe_one(idx: int, channel: LiveChannel) -> LiveProbeResult | None:
        if _cancelled(cancel):
            return None
        key = str(getattr(channel, "key", "") or "")
        deadline = time.monotonic() + max(2.5, eff_timeout + 1.5)
        ok_url, ssrf_msg = _validate_public_probe_url(
            getattr(channel, "url", ""),
            resolve_dns=resolve_dns,
            deadline=deadline,
        )
        if not ok_url:
            with results_lock:
                skipped_ssrf.append((idx, key))
            return LiveProbeResult(
                key=key,
                status=LiveHealthStatus.FAILED,
                latency_ms=0,
                message=ssrf_msg or "URL 不是公开地址",
                checked_at=effective_now,
            )

        sem = _host_sem(channel)
        if sem is not None:
            while not sem.acquire(timeout=0.05):
                if _cancelled(cancel):
                    return None
        try:
            if _cancelled(cancel):
                return None
            if invoker is not None:
                res = invoker(
                    channel,
                    timeout=eff_timeout,
                    cancel=cancel,
                    proxy=proxy,
                    resolve_dns=resolve_dns,
                )
            else:
                res = probe_channel(
                    channel,
                    timeout=eff_timeout,
                    cancel=cancel,
                    proxy=proxy,
                    resolve_dns=resolve_dns,
                )
                if now is not None:
                    res = replace(res, checked_at=effective_now)
        except Exception as exc:
            if _cancelled(cancel):
                return None
            status, msg = classify_live_failure(error=exc)
            res = LiveProbeResult(key=key, status=status, latency_ms=0, message=msg, checked_at=effective_now)
        finally:
            if sem is not None:
                sem.release()

        if _cancelled(cancel) and res.status == LiveHealthStatus.FAILED and "取消" in (res.message or ""):
            return None
        return res

    def _worker_loop() -> None:
        while not _cancelled(cancel):
            with iter_lock:
                item = next(work_iter, None)
            if item is None:
                return
            idx, channel = item
            res = _probe_one(idx, channel)
            if res is None:
                continue
            with results_lock:
                results_by_idx[idx] = res
            _notify(res)

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="live-cat-probe") as executor:
        futs = [executor.submit(_worker_loop) for _ in range(workers)]
        for fut in futs:
            fut.result()

    ordered_results = tuple(results_by_idx[i] for i in sorted(results_by_idx))
    skipped_ssrf_keys = tuple(k for _i, k in sorted(skipped_ssrf) if k)
    was_cancelled = _cancelled(cancel)

    persisted = False
    if health_store is not None and ordered_results and (not was_cancelled or persist_partial_on_cancel):
        health_store.apply_probe_results(ordered_results, flush_immediately=True)
        persisted = not bool(getattr(health_store, "last_write_error", ""))

    batch_health_map: dict[str, LiveHealth] = {}
    for res in ordered_results:
        if not res.key:
            continue
        prev = health_store.get(res.key) if health_store is not None else None
        if persisted and health_store is not None:
            batch_health_map[res.key] = health_store.get(res.key)
        else:
            batch_health_map[res.key] = res.to_health(prev)

    ranked_channels = rank_channels_by_health(
        category_channels,
        health_store=health_store,
        health_map=batch_health_map,
        now=effective_now,
    )
    reachable_count = sum(
        1 for r in ordered_results if r.status in {LiveHealthStatus.REACHABLE, LiveHealthStatus.VERIFIED}
    )
    failed_count = sum(1 for r in ordered_results if r.status in _FAILURE_STATUSES)
    return ActiveCategoryProbeReport(
        category=cat_label,
        results=ordered_results,
        ranked_channels=ranked_channels,
        cancelled=was_cancelled,
        persisted=persisted,
        skipped_ssrf_keys=skipped_ssrf_keys,
        probed_count=len(ordered_results),
        reachable_count=reachable_count,
        failed_count=failed_count,
    )
