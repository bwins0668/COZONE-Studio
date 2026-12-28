"""Loopback-only local HLS (.m3u8) & Range (.mp4) streaming proxy for COZONE Cinema.

FFmpeg 6/7 compatibility & security guarantees:
- Binds strictly to 127.0.0.1:0 (OS-assigned ephemeral port, zero LAN exposure).
- Every registered stream uses a random URL token; sub-segment URLs are HMAC-SHA256 signed.
- Every proxied sub-playlist, AES-128 key, and media segment URL includes a real FFmpeg-allowed
  path extension (`.m3u8`, `.key`, `.ts`, `.m4s`, `.mp4`, `.aac`, `.vtt`) before `?` so FFmpeg's
  `allowed_segment_extensions` check in `libavformat/hls.c` always succeeds.
- Strips bogus PNG/GIF wrapper headers prepended to disguised `.ts` segments when detected.
- Commercial DRM manifests (Widevine / FairPlay / PlayReady) are rejected cleanly with HTTP 422.
"""
from __future__ import annotations

from collections import Counter, OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import hmac
import html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import logging
import math
from pathlib import Path
import queue
import re
import secrets
import socket
import socketserver
import ssl
import subprocess
import sys
import threading
import time
from typing import Iterable, Iterator
from urllib.parse import parse_qs, quote, urljoin, urlsplit
import weakref

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import (
    ConnectTimeoutError,
    LocationParseError,
    NameResolutionError,
    NewConnectionError,
)
from urllib3.util.connection import (
    _DEFAULT_TIMEOUT,
    _set_socket_options,
    allowed_gai_family,
    create_connection as _urllib3_create_connection,
)
from urllib3.util.ssl_ import create_urllib3_context

from . import live_catalog

_log = logging.getLogger("cozone.cinema_proxy")

_ORIG_VALIDATE_PUBLIC_HTTP_URL = live_catalog.validate_public_http_url
_HTTP_POOL_CONNECTIONS = 96
_HTTP_POOL_MAXSIZE = 96
_OBFUSCATED_IPV4_RE = re.compile(
    r"^(?:0[xX][0-9a-fA-F]+|[0-9]+)(?:\.(?:0[xX][0-9a-fA-F]+|[0-9]+)){0,3}$"
)


def _parse_obfuscated_ipv4_literal(host: str) -> ipaddress.IPv4Address:
    """Parse POSIX/inet_aton numeric IPv4 forms (hex, octal, decimal int, short dotted) without DNS."""
    parts = host.split(".")
    nums: list[int] = []
    for part in parts:
        if part.startswith(("0x", "0X")):
            val = int(part, 16)
        elif len(part) > 1 and part.startswith("0"):
            if any(ch not in "01234567" for ch in part):
                raise live_catalog.PublicHTTPURLError("URL 主机名无效")
            val = int(part, 8)
        else:
            val = int(part, 10)
        if val < 0:
            raise live_catalog.PublicHTTPURLError("URL 主机名无效")
        nums.append(val)
    if len(nums) == 1:
        if nums[0] > 0xFFFFFFFF:
            raise live_catalog.PublicHTTPURLError("URL 主机名无效")
        packed = nums[0]
    elif len(nums) == 2:
        if nums[0] > 0xFF or nums[1] > 0xFFFFFF:
            raise live_catalog.PublicHTTPURLError("URL 主机名无效")
        packed = (nums[0] << 24) | nums[1]
    elif len(nums) == 3:
        if nums[0] > 0xFF or nums[1] > 0xFF or nums[2] > 0xFFFF:
            raise live_catalog.PublicHTTPURLError("URL 主机名无效")
        packed = (nums[0] << 24) | (nums[1] << 16) | nums[2]
    elif len(nums) == 4:
        if any(n > 0xFF for n in nums):
            raise live_catalog.PublicHTTPURLError("URL 主机名无效")
        packed = (nums[0] << 24) | (nums[1] << 16) | (nums[2] << 8) | nums[3]
    else:
        raise live_catalog.PublicHTTPURLError("URL 主机名无效")
    return ipaddress.IPv4Address(packed)


def _validate_public_url_syntactic(url: str) -> str:
    """Validate HTTP(S) URL syntax and literal IP/hostname SSRF bans with zero DNS calls (<0.1ms).

    Full public-IP DNS resolution & numeric-IP pinning run on the proxy worker thread before upstream connect.
    """
    try:
        validated = live_catalog.validate_public_http_url(url, resolve_dns=False)
    except TypeError:
        validated = live_catalog.validate_public_http_url(url)
    if live_catalog.validate_public_http_url is _ORIG_VALIDATE_PUBLIC_HTTP_URL:
        canonical_host = (urlsplit(validated).hostname or "").rstrip(".").lower()
        if _OBFUSCATED_IPV4_RE.fullmatch(canonical_host):
            try:
                ipaddress.ip_address(canonical_host)
            except ValueError:
                literal_v4 = _parse_obfuscated_ipv4_literal(canonical_host)
                live_catalog._public_address(literal_v4)
        else:
            try:
                ipaddress.ip_address(canonical_host)
            except ValueError:
                try:
                    canonical_host.encode("idna")
                except UnicodeError:
                    raise live_catalog.PublicHTTPURLError("URL 主机名无效") from None
    return validated


def _validate_public_url_full(url: str) -> str:
    """Run full public-IP DNS SSRF validation (on proxy worker threads only, never UI thread)."""
    try:
        return live_catalog.validate_public_http_url(url, resolve_dns=True)
    except TypeError:
        return live_catalog.validate_public_http_url(url)


def _is_encrypted_key_line(tag_line: str) -> bool:
    """Return True when an #EXT-X-KEY tag enables encryption (METHOD neither empty nor NONE)."""
    if not tag_line:
        return False
    method_up = _parse_hls_attrs(tag_line).get("METHOD", "").upper()
    return method_up not in ("", "NONE")

# Optional thread-local wall-clock deadline for the whole connect attempt chain (probe fast-fail).
_EGRESS_DEADLINE = threading.local()
# Thread-local active LocalCinemaProxy / stream token / connection for pre-header socket tracking.
_UPSTREAM_CTX = threading.local()
_TRACKED_SSL_CTX_LOCK = threading.Lock()
_TRACKED_SSL_CTX: ssl.SSLContext | None = None
_SENSITIVE_CROSS_ORIGIN_HEADERS: frozenset[str] = frozenset({"cookie", "authorization"})


def _current_egress_deadline() -> float | None:
    """Return the active thread-local egress deadline (monotonic seconds), or None."""
    val = getattr(_EGRESS_DEADLINE, "value", None)
    return float(val) if isinstance(val, (int, float)) else None


def _hostname_of(url: str) -> str:
    try:
        return (urlsplit(str(url or "")).hostname or "").rstrip(".").lower()
    except ValueError:
        return ""


def _strip_cross_origin_auth_headers(
    headers: dict[str, str],
    origin_url: str,
    target_url: str,
) -> dict[str, str]:
    """Strip Cookie & Authorization headers whenever target hostname differs from origin hostname."""
    orig_host = _hostname_of(origin_url)
    tgt_host = _hostname_of(target_url)
    if orig_host and tgt_host and orig_host != tgt_host:
        return {k: v for k, v in headers.items() if k.lower() not in _SENSITIVE_CROSS_ORIGIN_HEADERS}
    return dict(headers)

_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)
_DRM_KEYFORMAT_RE = re.compile(
    r'KEYFORMAT="?(?:urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed|com\.apple\.streamingkeydelivery|com\.microsoft\.playready)',
    re.I,
)
_URI_ATTR_RE = re.compile(r'URI\s*=\s*"([^"]+)"', re.I)
_TARGETDURATION_RE = re.compile(r"#EXT-X-TARGETDURATION:(\d+(?:\.\d+)?)")
_MEDIA_SEQ_RE = re.compile(r"#EXT-X-MEDIA-SEQUENCE:(\d+)")
_MAP_URI_RE = re.compile(r'#EXT-X-MAP:[^\n]*URI="([^"]+)"')
_MAX_M3U8_BYTES = 4 * 1024 * 1024
_ALLOWED_DIRECT_EXTS: tuple[str, ...] = (
    ".ts",
    ".m2ts",
    ".m4s",
    ".mp4",
    ".m4v",
    ".m4a",
    ".aac",
    ".aacp",
    ".mp3",
    ".ogg",
    ".oga",
    ".opus",
    ".flac",
    ".wav",
    ".weba",
    ".vtt",
    ".webvtt",
    ".key",
    ".m3u8",
)
_CONCRETE_MEDIA_EXTS: tuple[str, ...] = (
    ".ts",
    ".m2ts",
    ".m4s",
    ".mp4",
    ".m4v",
    ".m4a",
    ".aac",
    ".aacp",
    ".mp3",
    ".ogg",
    ".oga",
    ".opus",
    ".flac",
    ".wav",
    ".weba",
    ".vtt",
    ".webvtt",
    ".key",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".bmp",
)


def _is_m3u8_url(url: str) -> bool:
    """Return True if *url* looks like an HLS playlist rather than a concrete media segment.

    Notably, YouTube Live HLS segments contain ``/playlist/index.m3u8/sq/.../file/seg.ts``
    in the parent path — the final suffix ``.ts`` must win over the parent segment.
    """
    sp = urlsplit(url or "")
    path_low = (sp.path or "").lower()
    if any(path_low.endswith(ext) for ext in _CONCRETE_MEDIA_EXTS):
        return False
    if path_low.endswith(".m3u8"):
        return True
    query_low = (sp.query or "").lower()
    if "m3u8" in query_low:
        return True
    return False


def _is_direct_mp4_url(url: str) -> bool:
    """Return True if *url* points directly to an MP4/M4V stream rather than an HLS playlist."""
    if _is_m3u8_url(url):
        return False
    sp = urlsplit(url or "")
    path_low = (sp.path or "").lower()
    if path_low.endswith((".mp4", ".m4v")):
        return True
    query_low = (sp.query or "").lower()
    if ".mp4" in query_low and "m3u8" not in query_low:
        return True
    return False


def _normalize_content_type(raw: str) -> str:
    """Normalize duplicate upstream Content-Type headers like 'audio/mpeg, audio/mpeg'."""
    val = str(raw or "").strip()
    if not val:
        return ""
    if "," in val:
        for part in val.split(","):
            p = part.strip()
            if p:
                return p
    return val


_XSPF_LOC_RE = re.compile(
    r"<(?:[a-z0-9_-]+:)?location\b[^>]*>\s*(?:<!\[CDATA\[(.*?)\]\]>|([^<]+))\s*</(?:[a-z0-9_-]+:)?location>",
    re.IGNORECASE | re.DOTALL,
)
_ASX_REF_RE = re.compile(
    r"<ref\b[^>]*\bhref\s*=\s*(?:\"([^\"]+)\"|'([^']+)'|([^\s>]+))",
    re.IGNORECASE | re.DOTALL,
)


def _is_xml_radio_playlist_bytes(head: bytes) -> bool:
    if not head:
        return False
    low = head[:512].lower()
    if b"<html" in low or b"<!doctype html" in low:
        return False
    return (
        low.startswith((b"<asx", b"<?xml", b"<playlist"))
        and (
            b"<asx" in low
            or b"<playlist" in low
            or b"<tracklist" in low
            or b"xspf" in low
        )
    )


def _resolve_radio_candidate_url(raw_cand: str, base_url: str, *, unescape: bool = False) -> str:
    cand = html.unescape(raw_cand) if unescape else raw_cand
    cand = cand.strip()
    if not cand:
        return ""
    if cand.lower().startswith(("http://", "https://")):
        return cand
    if "://" not in cand and len(cand) < 512 and not any(c.isspace() for c in cand):
        joined = urljoin(base_url, cand)
        if joined.lower().startswith(("http://", "https://")):
            return joined
    return ""


def _extract_radio_playlist_url(raw_bytes: bytes, base_url: str) -> str:
    """Extract the first HTTP(S) stream URL from a non-HLS .pls, .m3u, .xspf, or .asx radio playlist."""
    try:
        text = raw_bytes.decode("utf-8", errors="ignore")
    except (AttributeError, TypeError, UnicodeError):
        return ""
    stripped = text.lstrip("\ufeff \t\r\n")
    if not stripped or stripped.startswith("#EXTM3U"):
        return ""
    low = stripped.lower()
    if stripped.startswith("<"):
        head_low = low[:512]
        if "<html" in head_low or "<!doctype html" in head_low:
            return ""
        # Windows Media / Icecast .asx playlist (<asx><entry><ref href="..."/></entry></asx>)
        if "<asx" in head_low:
            for match in _ASX_REF_RE.finditer(stripped):
                raw_href = match.group(1) or match.group(2) or match.group(3) or ""
                resolved = _resolve_radio_candidate_url(raw_href, base_url, unescape=True)
                if resolved:
                    return resolved
            return ""
        # XSPF XML playlist (<playlist><trackList><track><location>...</location></track></trackList></playlist>)
        if "<playlist" in head_low or "<tracklist" in head_low or "xspf" in head_low:
            for match in _XSPF_LOC_RE.finditer(stripped):
                cdata_val = match.group(1)
                text_val = match.group(2)
                raw_loc = cdata_val if cdata_val is not None else (text_val or "")
                resolved = _resolve_radio_candidate_url(raw_loc, base_url, unescape=(cdata_val is None))
                if resolved:
                    return resolved
            return ""
        return ""
    # Shoutcast / Icecast .pls playlist
    if "[playlist]" in low[:128]:
        for ln in stripped.splitlines():
            s = ln.strip()
            if s.lower().startswith("file") and "=" in s:
                cand = s.split("=", 1)[1].strip()
                if cand.lower().startswith(("http://", "https://")):
                    return cand
        return ""
    # Plain .m3u / .m3u8 non-HLS URL list (one URL per line, optionally with #EXTINF)
    for ln in stripped.splitlines():
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        resolved = _resolve_radio_candidate_url(s, base_url)
        if resolved:
            return resolved
    return ""


def create_connection(
    address: tuple[str, int],
    timeout=_DEFAULT_TIMEOUT,
    source_address: tuple[str, int] | None = None,
    socket_options=None,
) -> socket.socket:
    """Create a TCP socket and register it with the active LocalCinemaProxy BEFORE connect()."""
    proxy = getattr(_UPSTREAM_CTX, "proxy", None)
    if proxy is None:
        return _urllib3_create_connection(
            address,
            timeout,
            source_address=source_address,
            socket_options=socket_options,
        )
    token = str(getattr(_UPSTREAM_CTX, "token", "") or "")
    conn = getattr(_UPSTREAM_CTX, "conn", None)
    host, port = address
    if host.startswith("["):
        host = host.strip("[]")
    try:
        host.encode("idna")
    except UnicodeError:
        raise LocationParseError(f"'{host}', label empty or too long") from None

    err: OSError | None = None
    family = allowed_gai_family()
    for res in socket.getaddrinfo(host, port, family, socket.SOCK_STREAM):
        af, socktype, proto, _canonname, sa = res
        sock: socket.socket | None = None
        try:
            sock = socket.socket(af, socktype, proto)
            _set_socket_options(sock, socket_options)
            if socktype == socket.SOCK_STREAM:
                try:
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except OSError:
                    pass
            if timeout is not _DEFAULT_TIMEOUT:
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            if not proxy._register_inflight_upstream_socket(sock, token):
                sock.close()
                raise OSError("Stream cancelled before connect")
            if conn is not None and hasattr(conn, "_remember_tracked_sock"):
                conn._remember_tracked_sock(sock)
            sock.connect(sa)
            err = None
            return sock
        except OSError as exc:
            err = exc
            if sock is not None:
                proxy._unregister_inflight_upstream_socket(sock, token)
                try:
                    sock.close()
                except OSError:
                    pass
            if proxy._is_token_or_proxy_cancelled(token):
                raise
        except BaseException:
            if sock is not None:
                proxy._unregister_inflight_upstream_socket(sock, token)
                try:
                    sock.close()
                except OSError:
                    pass
            raise
    if err is not None:
        try:
            raise err
        finally:
            err = None
    raise OSError("getaddrinfo returns an empty list")


class _TrackedSSLSocket(ssl.SSLSocket):
    """SSLSocket registered into LocalCinemaProxy._inflight_upstream_sockets before TLS handshake."""

    def do_handshake(self, *args, **kwargs):
        proxy = getattr(_UPSTREAM_CTX, "proxy", None)
        if proxy is not None:
            token = str(getattr(_UPSTREAM_CTX, "token", "") or "")
            if not proxy._register_inflight_upstream_socket(self, token):
                LocalCinemaProxy._abort_socket(self)
                raise OSError("Stream cancelled before TLS handshake")
            conn = getattr(_UPSTREAM_CTX, "conn", None)
            if conn is not None and hasattr(conn, "_remember_tracked_sock"):
                conn._remember_tracked_sock(self)
        return super().do_handshake(*args, **kwargs)


class _TrackedSSLContext(ssl.SSLContext):
    """Thread-safe SSLContext subclass using _TrackedSSLSocket with idempotent CA/ALPN setup."""

    sslsocket_class = _TrackedSSLSocket

    def __init__(self, *args, **kwargs) -> None:
        self._cfg_lock = threading.Lock()
        self._loaded_ca: set[tuple[object, object]] = set()
        self._alpn_set: tuple[str, ...] | None = None

    def load_verify_locations(self, cafile=None, capath=None, cadata=None) -> None:
        if cadata is not None:
            with self._cfg_lock:
                super().load_verify_locations(cafile=cafile, capath=capath, cadata=cadata)
            return
        key = (cafile, capath)
        with self._cfg_lock:
            if key in self._loaded_ca:
                return
            super().load_verify_locations(cafile=cafile, capath=capath, cadata=None)
            self._loaded_ca.add(key)

    def set_alpn_protocols(self, alpn_protocols) -> None:
        key = tuple(alpn_protocols)
        with self._cfg_lock:
            if self._alpn_set == key:
                return
            super().set_alpn_protocols(alpn_protocols)
            self._alpn_set = key


def _get_tracked_ssl_context() -> ssl.SSLContext | None:
    global _TRACKED_SSL_CTX
    if _TRACKED_SSL_CTX is not None:
        return _TRACKED_SSL_CTX
    with _TRACKED_SSL_CTX_LOCK:
        if _TRACKED_SSL_CTX is None:
            try:
                base = create_urllib3_context()
                ctx = _TrackedSSLContext(ssl.PROTOCOL_TLS_CLIENT)
                ctx.minimum_version = base.minimum_version
                ctx.maximum_version = base.maximum_version
                ctx.options |= base.options
                ctx.verify_flags |= base.verify_flags
                if getattr(ctx, "post_handshake_auth", None) is not None:
                    ctx.post_handshake_auth = bool(getattr(base, "post_handshake_auth", True))
                ctx.verify_mode = base.verify_mode
                ctx.check_hostname = base.check_hostname
                ctx.hostname_checks_common_name = getattr(base, "hostname_checks_common_name", False)
                if getattr(base, "keylog_filename", None):
                    ctx.keylog_filename = base.keylog_filename
                ca_path = requests.certs.where()
                if ca_path:
                    ctx.load_verify_locations(cafile=ca_path)
                _TRACKED_SSL_CTX = ctx
            except (OSError, ssl.SSLError, AttributeError, TypeError):
                _log.debug("tracked ssl context init skipped", exc_info=True)
                return None
    return _TRACKED_SSL_CTX


class _TrackedConnectionMixin:
    """Register raw sockets & SSLSockets before connect/TLS/getresponse and unregister on close/release."""

    _proxy_ref: weakref.ReferenceType[LocalCinemaProxy] | None = None

    def _get_proxy(self) -> LocalCinemaProxy | None:
        ref = getattr(self, "_proxy_ref", None)
        if ref is not None:
            proxy = ref()
            if proxy is not None:
                return proxy
        return getattr(_UPSTREAM_CTX, "proxy", None)

    def _remember_tracked_sock(self, sock: object | None) -> None:
        if sock is None:
            return
        tracked = getattr(self, "_tracked_socks", None)
        if tracked is None:
            tracked = set()
            self._tracked_socks = tracked
        tracked.add(sock)

    def _track_sock(self, sock: object | None) -> bool:
        if sock is None:
            return True
        proxy = self._get_proxy()
        if proxy is None:
            return True
        token = str(getattr(_UPSTREAM_CTX, "token", "") or "")
        if not proxy._register_inflight_upstream_socket(sock, token):
            LocalCinemaProxy._abort_socket(sock)
            return False
        self._remember_tracked_sock(sock)
        return True

    def _prune_detached_socks(self) -> None:
        tracked = getattr(self, "_tracked_socks", None)
        if not tracked:
            return
        cur_sock = getattr(self, "sock", None)
        proxy = self._get_proxy()
        for s in list(tracked):
            if s is cur_sock:
                continue
            try:
                if hasattr(s, "fileno") and s.fileno() == -1:
                    tracked.discard(s)
                    if proxy is not None:
                        proxy._unregister_inflight_upstream_socket(s)
            except OSError:
                tracked.discard(s)
                if proxy is not None:
                    proxy._unregister_inflight_upstream_socket(s)

    def _untrack_all_socks(self) -> None:
        tracked = getattr(self, "_tracked_socks", None)
        if not tracked:
            return
        socks = list(tracked)
        tracked.clear()
        proxy = self._get_proxy()
        if proxy is not None:
            for s in socks:
                proxy._unregister_inflight_upstream_socket(s)

    def _new_conn(self) -> socket.socket:
        proxy = self._get_proxy()
        prev_proxy = getattr(_UPSTREAM_CTX, "proxy", None)
        prev_conn = getattr(_UPSTREAM_CTX, "conn", None)
        if proxy is not None:
            _UPSTREAM_CTX.proxy = proxy
        _UPSTREAM_CTX.conn = self
        try:
            sock = create_connection(
                (self._dns_host, self.port),
                self.timeout,
                source_address=self.source_address,
                socket_options=self.socket_options,
            )
        except socket.gaierror as e:
            raise NameResolutionError(self.host, self, e) from e
        except socket.timeout as e:
            raise ConnectTimeoutError(
                self,
                f"Connection to {self.host} timed out. (connect timeout={self.timeout})",
            ) from e
        except OSError as e:
            raise NewConnectionError(
                self,
                f"Failed to establish a new connection: {e}",
            ) from e
        finally:
            _UPSTREAM_CTX.proxy = prev_proxy
            _UPSTREAM_CTX.conn = prev_conn
        sys.audit("http.client.connect", self, self.host, self.port)
        self._remember_tracked_sock(sock)
        return sock

    def connect(self) -> None:
        proxy = self._get_proxy()
        prev_proxy = getattr(_UPSTREAM_CTX, "proxy", None)
        prev_conn = getattr(_UPSTREAM_CTX, "conn", None)
        if proxy is not None:
            _UPSTREAM_CTX.proxy = proxy
        _UPSTREAM_CTX.conn = self
        try:
            super().connect()
        except BaseException:
            self._untrack_all_socks()
            raise
        finally:
            _UPSTREAM_CTX.proxy = prev_proxy
            _UPSTREAM_CTX.conn = prev_conn
        if self.sock is not None:
            if not self._track_sock(self.sock):
                self._untrack_all_socks()
                raise NewConnectionError(self, "Stream cancelled during connect")
            self._prune_detached_socks()

    def request(self, *args, **kwargs) -> None:
        if self.sock is not None and not self._track_sock(self.sock):
            raise OSError("Stream cancelled before request")
        super().request(*args, **kwargs)

    def getresponse(self):
        if self.sock is not None and not self._track_sock(self.sock):
            raise OSError("Stream cancelled before getresponse")
        return super().getresponse()

    def close(self) -> None:
        try:
            super().close()
        finally:
            self._untrack_all_socks()


class _TrackedHTTPConnection(_TrackedConnectionMixin, HTTPConnection):
    pass


class _TrackedHTTPSConnection(_TrackedConnectionMixin, HTTPSConnection):
    pass


class _PublicConnectionMixin:
    """Connect only to numeric addresses authorized during this socket creation."""

    def _new_conn(self) -> socket.socket:
        host = self._dns_host or self.host
        deadline = getattr(_EGRESS_DEADLINE, "value", None)
        try:
            if deadline is not None:
                addresses = live_catalog.resolve_public_addresses(host, self.port, deadline=deadline)
            else:
                addresses = live_catalog.resolve_public_addresses(host, self.port)
        except (OSError, ValueError) as error:
            raise NewConnectionError(self, "Public egress denied") from error
        proxy = self._get_proxy()
        prev_proxy = getattr(_UPSTREAM_CTX, "proxy", None)
        prev_conn = getattr(_UPSTREAM_CTX, "conn", None)
        if proxy is not None:
            _UPSTREAM_CTX.proxy = proxy
        _UPSTREAM_CTX.conn = self
        last_error = None
        try:
            for _family, _kind, _proto, address in addresses:
                attempt_timeout = self.timeout
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0.2:
                        break
                    attempt_timeout = min(attempt_timeout, remaining) if attempt_timeout else remaining
                try:
                    # create_connection receives a numeric IP, so it cannot perform a
                    # second DNS lookup. HTTPS still wraps this socket using self.host
                    # for certificate verification and SNI.
                    sock = create_connection(
                        (address[0], self.port),
                        attempt_timeout,
                        source_address=self.source_address,
                        socket_options=self.socket_options,
                    )
                except socket.gaierror as error:
                    last_error = error
                    continue
                except socket.timeout as error:
                    last_error = error
                    continue
                except OSError as error:
                    last_error = error
                    if proxy is not None and proxy._is_token_or_proxy_cancelled(
                        str(getattr(_UPSTREAM_CTX, "token", "") or "")
                    ):
                        break
                    continue
                sys.audit("http.client.connect", self, self.host, self.port)
                self._remember_tracked_sock(sock)
                return sock
        finally:
            _UPSTREAM_CTX.proxy = prev_proxy
            _UPSTREAM_CTX.conn = prev_conn
        raise NewConnectionError(self, f"Public connection failed: {last_error}")


class _PublicHTTPConnection(_PublicConnectionMixin, _TrackedHTTPConnection):
    pass


class _PublicHTTPSConnection(_PublicConnectionMixin, _TrackedHTTPSConnection):
    pass


class _TrackedHTTPConnectionPool(HTTPConnectionPool):
    ConnectionCls = _TrackedHTTPConnection

    def _put_conn(self, conn) -> None:
        if conn is not None and hasattr(conn, "_untrack_all_socks"):
            conn._untrack_all_socks()
        super()._put_conn(conn)


class _TrackedHTTPSConnectionPool(HTTPSConnectionPool):
    ConnectionCls = _TrackedHTTPSConnection

    def _put_conn(self, conn) -> None:
        if conn is not None and hasattr(conn, "_untrack_all_socks"):
            conn._untrack_all_socks()
        super()._put_conn(conn)


class _PublicHTTPConnectionPool(_TrackedHTTPConnectionPool):
    ConnectionCls = _PublicHTTPConnection


class _PublicHTTPSConnectionPool(_TrackedHTTPSConnectionPool):
    ConnectionCls = _PublicHTTPSConnection


def _make_tracked_pool_classes(
    proxy_ref: weakref.ReferenceType[LocalCinemaProxy] | None,
    *,
    public_only: bool = False,
) -> dict[str, type[HTTPConnectionPool]]:
    if public_only:
        class _BoundPublicHTTPConn(_PublicHTTPConnection):
            _proxy_ref = proxy_ref

        class _BoundPublicHTTPSConn(_PublicHTTPSConnection):
            _proxy_ref = proxy_ref

        class _BoundPublicHTTPPool(_PublicHTTPConnectionPool):
            ConnectionCls = _BoundPublicHTTPConn

        class _BoundPublicHTTPSPool(_PublicHTTPSConnectionPool):
            ConnectionCls = _BoundPublicHTTPSConn

        return {"http": _BoundPublicHTTPPool, "https": _BoundPublicHTTPSPool}

    class _BoundTrackedHTTPConn(_TrackedHTTPConnection):
        _proxy_ref = proxy_ref

    class _BoundTrackedHTTPSConn(_TrackedHTTPSConnection):
        _proxy_ref = proxy_ref

    class _BoundTrackedHTTPPool(_TrackedHTTPConnectionPool):
        ConnectionCls = _BoundTrackedHTTPConn

    class _BoundTrackedHTTPSPool(_TrackedHTTPSConnectionPool):
        ConnectionCls = _BoundTrackedHTTPSConn

    return {"http": _BoundTrackedHTTPPool, "https": _BoundTrackedHTTPSPool}


class _TrackedHTTPAdapter(HTTPAdapter):
    """HTTPAdapter binding per-proxy pre-header socket tracking onto HTTP/HTTPS pools."""

    def __init__(
        self,
        *args,
        proxy_ref: weakref.ReferenceType[LocalCinemaProxy] | None = None,
        **kwargs,
    ) -> None:
        self._proxy_ref = proxy_ref
        super().__init__(*args, **kwargs)

    def _tracked_pool_classes(self) -> dict[str, type[HTTPConnectionPool]]:
        return _make_tracked_pool_classes(self._proxy_ref, public_only=False)

    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)
        self.poolmanager.pool_classes_by_scheme = self._tracked_pool_classes()

    def proxy_manager_for(self, proxy, **proxy_kwargs):
        manager = super().proxy_manager_for(proxy, **proxy_kwargs)
        if not str(proxy or "").lower().startswith("socks"):
            manager.pool_classes_by_scheme = self._tracked_pool_classes()
        return manager

    def build_connection_pool_key_attributes(self, request, verify, cert=None):
        host_params, pool_kwargs = super().build_connection_pool_key_attributes(request, verify, cert=cert)
        if host_params.get("scheme") == "https" and verify is True and cert is None:
            existing_ctx = pool_kwargs.get("ssl_context")
            if existing_ctx is None or (
                isinstance(existing_ctx, ssl.SSLContext)
                and getattr(existing_ctx, "sslsocket_class", None) is not _TrackedSSLSocket
            ):
                tracked_ctx = _get_tracked_ssl_context()
                if tracked_ctx is not None:
                    pool_kwargs = dict(pool_kwargs)
                    pool_kwargs["ssl_context"] = tracked_ctx
        return host_params, pool_kwargs


class _PublicHTTPAdapter(_TrackedHTTPAdapter):
    def _tracked_pool_classes(self) -> dict[str, type[HTTPConnectionPool]]:
        return _make_tracked_pool_classes(self._proxy_ref, public_only=True)

    def proxy_manager_for(self, proxy, **proxy_kwargs):
        raise ValueError("public_only streams do not support proxy URLs")


class _CrossOriginAuthStripMixin:
    """Strip Cookie & Authorization headers across cross-host HTTP redirects."""

    def rebuild_auth(self, prepared_request, response):
        orig_url = getattr(getattr(response, "request", None), "url", "") or getattr(response, "url", "")
        orig_host = _hostname_of(orig_url)
        new_host = _hostname_of(prepared_request.url)
        if orig_host and new_host and orig_host != new_host:
            for hdr in list(prepared_request.headers.keys()):
                if hdr.lower() in _SENSITIVE_CROSS_ORIGIN_HEADERS:
                    prepared_request.headers.pop(hdr, None)
        return super().rebuild_auth(prepared_request, response)


class _SafeProxySession(_CrossOriginAuthStripMixin, requests.Session):
    """Requests session that strips Cookie & Authorization on cross-host redirects."""


class _PublicSession(_CrossOriginAuthStripMixin, requests.Session):
    """Validate each request and redirect target before Requests can send it."""

    def request(self, method, url, **kwargs):
        if kwargs.get("proxies") or self.proxies:
            raise ValueError("public_only streams do not support proxy URLs")
        live_catalog.validate_public_http_url(url)
        return super().request(method, url, **kwargs)

    def rebuild_auth(self, prepared_request, response):
        # Requests calls this for every redirect before sending the next hop.
        live_catalog.validate_public_http_url(prepared_request.url)
        return super().rebuild_auth(prepared_request, response)


class _PublicProxiedSession(_CrossOriginAuthStripMixin, requests.Session):
    """Public-target SSRF validation on every hop, egress via a user-trusted proxy.

    A remote proxy performs its own DNS so socket-level pinning is impossible;
    instead every request URL and redirect target must resolve exclusively to
    public addresses before the hop is sent (v0.81 opt-in live proxy mode).
    """

    def __init__(self, proxy_url: str) -> None:
        super().__init__()
        self.proxies = {"http": proxy_url, "https": proxy_url}

    def request(self, method, url, **kwargs):
        if kwargs.get("proxies"):
            raise ValueError("public_only streams do not support per-request proxy overrides")
        live_catalog.validate_public_http_url(url)
        return super().request(method, url, **kwargs)

    def rebuild_auth(self, prepared_request, response):
        live_catalog.validate_public_http_url(prepared_request.url)
        return super().rebuild_auth(prepared_request, response)


def _classify_hls_playlist(text: str) -> str:
    """master (multi-variant) / vod (finite) / live (sliding window, must never be cached)."""
    if "#EXT-X-STREAM-INF" in text:
        return "master"
    if "#EXT-X-ENDLIST" in text or "#EXT-X-PLAYLIST-TYPE:VOD" in text:
        return "vod"
    return "live"


@dataclass
class _RegisteredStream:
    token: str
    url: str
    headers: dict[str, str] = field(default_factory=dict)
    proxy: str | None = None
    filter_ads: bool = True
    ad_strip: bool = True
    public_only: bool = False
    segments: list[str] = field(default_factory=list)
    seg_index: dict[str, int] = field(default_factory=dict)
    last_seg_idx: int = -1
    prefetch_gen: int = 0
    trusted_proxy: str | None = None
    is_live: bool = False
    is_audio: bool = False
    is_remux: bool = False
    force_ffmpeg_wav: bool = False
    audio_ext: str = ""
    target_duration: float = 0.0
    last_media_seq: int = -1
    seq_rollbacks: int = 0
    consecutive_seg_errors: int = 0
    init_map_url: str = ""
    selected_bandwidth_bps: int = 0
    measured_bitrate_bps: int = 0
    last_manifest_error: str = ""
    manifest_http_status: int = 0
    ads_stripped_segments: int = 0
    ads_stripped_seconds: float = 0.0
    timeshift_ring: OrderedDict[str, dict[str, object]] = field(default_factory=OrderedDict)
    _timeshift_ram_box: list[int] = field(default_factory=lambda: [0])
    _bw_window: deque[tuple[float, int]] = field(default_factory=deque)
    _bw_window_total: int = 0
    cancelled: bool = False
    root_token: str = ""
    _child_tokens: dict[str, str] = field(default_factory=dict)
    last_access_ts: float = field(default_factory=time.monotonic)
    last_bytes_ts: float = 0.0
    access_seq: int = 0
    pin_gen: int = 0
    start_sec: float = 0.0
    audio_offset_ms: int = 0
    is_prewarm: bool = False
    was_prewarmed: bool = False
    encrypted_segments: set[str] = field(default_factory=set)

    @property
    def timeshift_ram_bytes(self) -> int:
        return int(self._timeshift_ram_box[0])

    @timeshift_ram_bytes.setter
    def timeshift_ram_bytes(self, value: int) -> None:
        self._timeshift_ram_box[0] = max(0, int(value))


_TIMESHIFT_MAX_SEGMENTS = 48
_TIMESHIFT_MAX_BYTES = 64 * 1024 * 1024
_STARTUP_BURST_SEGMENTS = 2
_HEAD_PREFETCH_SEGMENTS = 3
_DEFAULT_CACHE_TTL = 120.0
_PREWARM_CACHE_TTL = 600.0
_MP4_PREWARM_HEADER_BYTES = 512 * 1024  # 512 KiB (Range: bytes=0-524287) for ftyp+moov fast-start
_MAX_206_DRAIN_BYTES = 65536
_BW_BATCH_BYTES = 256 * 1024
_BW_BATCH_INTERVAL_SEC = 0.1
_PROXY_SERVER_MAX_WORKERS = 32
_PROXY_REQUEST_QUEUE_SIZE = 64
_MAX_PREWARM_AES_KEYS = 4
_MAX_AUDIO_OFFSET_MS = 30_000

_AD_PATH_RE = re.compile(
    r"(?:^|/)(?:adjump|ads?|ad[-_]?insert|ad[-_]?break|advert|guanggao|promo|sponsor|commercial|preroll|midroll|postroll|ssai)(?:/|[._-])",
    re.I,
)

_AUDIO_MIME_BY_EXT: dict[str, str] = {
    "flac": "audio/flac",
    "wav": "audio/wav",
    "mp3": "audio/mpeg",
    "m4a": "audio/mp4",
    "aac": "audio/aac",
    "ogg": "audio/ogg",
    "opus": "audio/opus",
    "aiff": "audio/aiff",
    "aif": "audio/aiff",
    "wma": "audio/x-ms-wma",
    "alac": "audio/mp4",
    "dsf": "audio/x-dsf",
    "dff": "audio/x-dff",
    "ape": "audio/x-ape",
}


def _url_dir_signature(abs_url: str) -> tuple[str, str]:
    sp = urlsplit(abs_url)
    host = (sp.hostname or "").lower()
    path = sp.path or ""
    parent = path.rsplit("/", 1)[0] if "/" in path else ""
    return host, parent


class _BoundedByteCache:
    """Thread-safe bounded LRU byte cache for HLS manifests, keys, MP4 headers, and prefetched TS chunks."""

    def __init__(self, *, max_entries: int = 12, max_bytes: int = 24 * 1024 * 1024):
        self._lock = threading.Lock()
        self._max_entries = max_entries
        self._max_bytes = max_bytes
        self._total = 0
        self._data: OrderedDict[str, tuple[float, bytes, str]] = OrderedDict()
        self._pinned: set[str] = set()

    def get(self, key: str, *, ttl: float = 300.0) -> tuple[bytes, str] | None:
        now = time.monotonic()
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return None
            ts, payload, ctype = entry
            if now - ts > ttl:
                self._data.pop(key, None)
                self._pinned.discard(key)
                self._total = max(0, self._total - len(payload))
                return None
            self._data.move_to_end(key)
            return payload, ctype

    def put(self, key: str, payload: bytes, ctype: str = "", *, pinned: bool = False) -> None:
        sz = len(payload)
        if sz == 0 or sz > 8 * 1024 * 1024:
            return
        now = time.monotonic()
        with self._lock:
            old = self._data.pop(key, None)
            if old is not None:
                self._total = max(0, self._total - len(old[1]))
            if pinned:
                self._pinned.add(key)
            else:
                self._pinned.discard(key)
            while (len(self._data) >= self._max_entries or self._total + sz > self._max_bytes) and self._data:
                evict_k = None
                for cand_k in self._data:
                    if cand_k not in self._pinned:
                        evict_k = cand_k
                        break
                if evict_k is not None:
                    _t, p, _c = self._data.pop(evict_k)
                    self._total = max(0, self._total - len(p))
                else:
                    ev_k, (_t, p, _c) = self._data.popitem(last=False)
                    self._pinned.discard(ev_k)
                    self._total = max(0, self._total - len(p))
            self._data[key] = (now, payload, ctype)
            self._total += sz

    def discard(self, key: str) -> None:
        with self._lock:
            old = self._data.pop(key, None)
            self._pinned.discard(key)
            if old is not None:
                self._total = max(0, self._total - len(old[1]))

    def discard_prefix(self, prefix: str) -> list[str]:
        removed: list[str] = []
        with self._lock:
            for k in list(self._data.keys()):
                if k.startswith(prefix):
                    old = self._data.pop(k, None)
                    self._pinned.discard(k)
                    if old is not None:
                        self._total = max(0, self._total - len(old[1]))
                    removed.append(k)
        return removed

    def unpin_prefix(self, prefix: str) -> None:
        with self._lock:
            for k in list(self._pinned):
                if k.startswith(prefix):
                    self._pinned.discard(k)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()
            self._pinned.clear()
            self._total = 0


def _proxy_filename(
    abs_url: str,
    *,
    is_key: bool = False,
    is_playlist: bool = False,
    is_hls_segment: bool = False,
) -> str:
    """Choose a real FFmpeg-allowed filename extension for the local proxy path."""
    if is_key:
        return "enc.key"
    sp = urlsplit(abs_url)
    path_low = (sp.path or "").lower()
    if is_playlist or _is_m3u8_url(abs_url):
        return "playlist.m3u8"
    for ext in _ALLOWED_DIRECT_EXTS:
        if path_low.endswith(ext):
            return f"media{ext}"
    if is_hls_segment:
        # Disguised extensions (.png/.jpg/.js) or extensionless TS chunks -> .ts for FFmpeg hls.c
        return "chunk.ts"
    # Top-level non-HLS direct streams (e.g. Icecast/Shoutcast radio without extension):
    # keep neutral filename so proxy preserves upstream audio/* Content-Type instead of video/mp2t.
    return "stream.bin"


_TS_SYNC_BYTE = 0x47
_TS_PACKET_SIZE = 188
_TS_PREFIX_SCAN_LIMIT = 4096
_TS_MIN_PROBE_BYTES = _TS_PREFIX_SCAN_LIMIT + (_TS_PACKET_SIZE * 2) + 1
_DISGUISED_IMAGE_PREFIXES: tuple[bytes, ...] = (
    b"\x89PNG",
    b"GIF8",
    b"BM",
    b"\xff\xd8\xff",
)
_FMP4_BOX_TYPES: frozenset[bytes] = frozenset({
    b"ftyp",
    b"moof",
    b"styp",
    b"moov",
    b"sidx",
    b"emsg",
    b"prft",
})


def _is_untouched_media_header(data: bytes) -> bool:
    """Return True if *data* starts with normal MPEG-TS, valid fMP4, ID3, or ADTS AAC."""
    if not data:
        return True
    # Check disguised image headers BEFORE 0x47 because 'G' in b"GIF8" IS 0x47!
    if data.startswith(_DISGUISED_IMAGE_PREFIXES):
        if (
            data[0] == _TS_SYNC_BYTE
            and len(data) > (_TS_PACKET_SIZE * 2)
            and data[_TS_PACKET_SIZE] == _TS_SYNC_BYTE
            and data[_TS_PACKET_SIZE * 2] == _TS_SYNC_BYTE
        ):
            return True
        return False
    if data[0] == _TS_SYNC_BYTE:
        return True
    if len(data) >= 8 and data[4:8] in _FMP4_BOX_TYPES:
        box_size = int.from_bytes(data[:4], "big")
        if box_size in (0, 1) or box_size >= 8:
            return True
    if data.startswith(b"ID3"):
        return True
    if (
        len(data) >= 3
        and data[0] == 0xFF
        and (data[1] & 0xF6) == 0xF0
        and ((data[2] >> 2) & 0x0F) <= 12
    ):
        return True
    return False


def strip_disguised_ts_prefix(data: bytes) -> bytes:
    """Strip fake image headers (PNG/GIF/BMP/JPEG) or non-0x47 padding prepended before MPEG-TS packets.

    Scans the first 4096 bytes for the earliest offset ``off`` where
    ``data[off] == 0x47``, ``data[off + 188] == 0x47``, and ``data[off + 376] == 0x47``.
    Leaves normal MPEG-TS, fMP4 (``ftyp``/``moof``/``styp``), and ID3/ADTS AAC segments untouched.
    """
    if not data:
        return data
    raw = bytes(data) if not isinstance(data, bytes) else data
    if _is_untouched_media_header(raw):
        return raw
    stride2 = _TS_PACKET_SIZE * 2
    if len(raw) <= stride2 + 1:
        return raw
    limit = min(_TS_PREFIX_SCAN_LIMIT, len(raw) - stride2)
    pos = raw.find(_TS_SYNC_BYTE, 1, limit)
    while pos != -1:
        if raw[pos + _TS_PACKET_SIZE] == _TS_SYNC_BYTE and raw[pos + stride2] == _TS_SYNC_BYTE:
            return raw[pos:]
        pos = raw.find(_TS_SYNC_BYTE, pos + 1, limit)
    return raw


def _strip_fake_image_ts_header(chunk: bytes) -> bytes:
    """Backwards-compatible alias for :func:`strip_disguised_ts_prefix`."""
    return strip_disguised_ts_prefix(chunk)


_ATTR_PAIR_RE = re.compile(r'([A-Za-z0-9_-]+)=("([^"]*)"|([^,\s]+))')


def _parse_hls_attrs(tag_line: str) -> dict[str, str]:
    body = tag_line.split(":", 1)[1] if ":" in tag_line else ""
    out: dict[str, str] = {}
    for m in _ATTR_PAIR_RE.finditer(body):
        out[m.group(1).upper()] = m.group(3) if m.group(3) is not None else (m.group(4) or "")
    return out


def _extract_selected_bandwidth_bps(text: str) -> int:
    """Return the highest declared BANDWIDTH/AVERAGE-BANDWIDTH (bits/sec) in a master playlist."""
    best_bw = 0
    for ln in (text or "").splitlines():
        st = ln.strip()
        if st.startswith("#EXT-X-STREAM-INF:"):
            attrs = _parse_hls_attrs(st)
            raw = attrs.get("AVERAGE-BANDWIDTH") or attrs.get("BANDWIDTH") or ""
            try:
                bw = int(float(raw))
            except ValueError:
                bw = 0
            if bw > best_bw:
                best_bw = bw
    return best_bw


def _prune_live_master_playlist(text: str) -> str:
    """Keep only the single best playable HD H.264 variant (plus its audio group) for fast live startup."""
    lines = (text or "").splitlines()
    variants: list[tuple[int, int, dict[str, str]]] = []
    idx = 0
    while idx < len(lines):
        stripped = lines[idx].strip()
        if stripped.startswith("#EXT-X-STREAM-INF:"):
            attrs = _parse_hls_attrs(stripped)
            uri_idx = idx + 1
            while uri_idx < len(lines) and (not lines[uri_idx].strip() or lines[uri_idx].strip().startswith("#")):
                uri_idx += 1
            if uri_idx < len(lines):
                variants.append((idx, uri_idx, attrs))
                idx = uri_idx + 1
                continue
        idx += 1
    if len(variants) < 2:
        return text

    def _score(entry: tuple[int, int, dict[str, str]]) -> tuple[int, int, int, int, int]:
        attrs = entry[2]
        res = attrs.get("RESOLUTION", "")
        height = 0
        if "x" in res.lower():
            try:
                height = int(res.lower().split("x", 1)[1])
            except ValueError:
                height = 0
        try:
            bw = int(attrs.get("AVERAGE-BANDWIDTH") or attrs.get("BANDWIDTH") or 0)
        except ValueError:
            bw = 0
        codecs = attrs.get("CODECS", "").lower()
        is_video = (height > 0) or ("avc1" in codecs) or ("hvc1" in codecs) or ("hev1" in codecs) or (not codecs and bw >= 300_000)
        is_h264 = ("avc1" in codecs) or (not codecs)
        under_1080 = height <= 1080
        return (1 if is_video else 0, 1 if under_1080 else 0, 1 if is_h264 else 0, height if under_1080 else 0, bw)

    best = max(variants, key=_score)
    keep_variant_lines = {best[0], best[1]}
    drop_variant_lines = {i for s, u, _ in variants for i in (s, u)} - keep_variant_lines
    wanted_audio = best[2].get("AUDIO", "")
    wanted_subs = best[2].get("SUBTITLES", "")

    audio_kept = 0
    out: list[str] = []
    for i, ln in enumerate(lines):
        if i in drop_variant_lines:
            continue
        stripped = ln.strip()
        if stripped.startswith("#EXT-X-MEDIA:"):
            attrs = _parse_hls_attrs(stripped)
            mtype = attrs.get("TYPE", "").upper()
            gid = attrs.get("GROUP-ID", "")
            if mtype == "AUDIO":
                if wanted_audio and gid != wanted_audio:
                    continue
                if audio_kept >= 2 and attrs.get("DEFAULT", "").upper() != "YES":
                    continue
                audio_kept += 1
            elif mtype == "SUBTITLES" and wanted_subs and gid != wanted_subs:
                continue
        out.append(ln)
    return "\n".join(out) + "\n"


def rewrite_m3u8_manifest(
    text: str,
    base_url: str,
    *,
    sign_url_fn,
    filter_discontinuity_ads: bool = False,
    stats_out: dict[str, int | float] | None = None,
    validate_public: bool = False,
    encrypted_segs_out: set[str] | None = None,
) -> tuple[str, bool]:
    """Rewrite an HLS manifest so child playlists, keys, and segments flow through FFmpeg-safe local proxy URLs.

    ``sign_url_fn`` is called as ``sign_url_fn(abs_url, is_key=..., is_playlist=...)`` (or legacy 1-arg ``sign_url_fn(abs_url)``).
    When ``validate_public=True``, ``live_catalog.validate_public_http_url`` is memoized per ``(scheme, host, port)``
    within this single rewrite call so multi-hundred-segment manifests perform one DNS check per unique origin.
    Returns ``(rewritten_text, has_commercial_drm)``.
    """
    if _DRM_KEYFORMAT_RE.search(text or ""):
        return "", True

    if stats_out is not None:
        stats_out["ads_stripped_segments"] = 0
        stats_out["ads_stripped_seconds"] = 0.0
        stats_out["aes_key_rotations"] = 0
    if encrypted_segs_out is not None:
        encrypted_segs_out.clear()

    validated_origins: set[tuple[str, str, int]] = set()

    def _validate_public_once(abs_u: str) -> None:
        if not validate_public:
            return
        text_u = str(abs_u or "").strip()
        if (
            len(text_u) > 8192
            or "\\" in text_u
            or any(ord(ch) <= 32 or ord(ch) == 127 for ch in text_u)
        ):
            live_catalog.validate_public_http_url(abs_u)
            return
        try:
            sp = urlsplit(text_u)
            scheme = (sp.scheme or "").lower()
            host = (sp.hostname or "").rstrip(".").lower()
            port = sp.port
            if port is None:
                port = 443 if scheme == "https" else (80 if scheme == "http" else 0)
        except ValueError:
            live_catalog.validate_public_http_url(abs_u)
            return
        if (
            scheme not in ("http", "https")
            or not host
            or sp.username is not None
            or sp.password is not None
            or port <= 0
        ):
            live_catalog.validate_public_http_url(abs_u)
            return
        origin = (scheme, host, int(port))
        if origin in validated_origins:
            return
        live_catalog.validate_public_http_url(abs_u)
        validated_origins.add(origin)

    def _call_sign(
        abs_u: str,
        *,
        is_key: bool = False,
        is_playlist: bool = False,
        is_init_map: bool = False,
    ) -> str:
        _validate_public_once(abs_u)
        try:
            return sign_url_fn(
                abs_u,
                is_key=is_key,
                is_playlist=is_playlist,
                is_init_map=is_init_map,
            )
        except TypeError:
            try:
                return sign_url_fn(abs_u, is_key=is_key, is_playlist=is_playlist)
            except TypeError:
                return sign_url_fn(abs_u)

    raw_lines = (text or "").splitlines()
    had_endlist = any(ln.strip() == "#EXT-X-ENDLIST" for ln in raw_lines)

    # Smart VOD discontinuity ad-block filter:
    # (a) segment URL host or directory prefix diverges from majority feature segments AND block duration <= 120s
    # (b) block matches ad-insertion path markers OR short anomalous duration (<= 45s between two discontinuities
    #     while main feature blocks >= 180s)
    # Safety guard: NEVER strip if doing so removes > 35% of total playlist segments.
    if filter_discontinuity_ads and "#EXT-X-DISCONTINUITY" in text:
        header_lines: list[str] = []
        body_lines: list[str] = []
        in_body = False
        for ln in raw_lines:
            st = ln.strip()
            if st == "#EXT-X-ENDLIST":
                continue
            if not in_body:
                if (
                    st == "#EXT-X-DISCONTINUITY"
                    or st.startswith("#EXTINF:")
                    or st.startswith("#EXT-X-KEY:")
                    or st.startswith("#EXT-X-MAP:")
                    or (st and not st.startswith("#"))
                ):
                    in_body = True
                    body_lines.append(ln)
                else:
                    header_lines.append(ln)
            else:
                body_lines.append(ln)

        blocks: list[list[str]] = [[]]
        for ln in body_lines:
            if ln.strip() == "#EXT-X-DISCONTINUITY":
                if blocks[-1]:
                    blocks.append([ln])
                else:
                    blocks[-1].append(ln)
            else:
                blocks[-1].append(ln)
        blocks = [b for b in blocks if b]

        all_seg_hosts: list[str] = []
        all_seg_sigs: list[tuple[str, str]] = []
        block_segs: list[list[str]] = []
        block_durs: list[float] = []
        for blk in blocks:
            s_urls: list[str] = []
            dur = 0.0
            for x in blk:
                sx = x.strip()
                if sx.startswith("#EXTINF:"):
                    try:
                        dur += float(sx.split(":", 1)[1].split(",", 1)[0])
                    except ValueError:
                        pass
                elif sx and not sx.startswith("#"):
                    abs_u = urljoin(base_url, sx)
                    s_urls.append(abs_u)
                    h, pdir = _url_dir_signature(abs_u)
                    if h:
                        all_seg_hosts.append(h)
                        all_seg_sigs.append((h, pdir))
            block_segs.append(s_urls)
            block_durs.append(dur)

        total_segs = len(all_seg_sigs)
        dominant_host = Counter(all_seg_hosts).most_common(1)[0][0] if all_seg_hosts else ""
        dominant_sig = Counter(all_seg_sigs).most_common(1)[0][0] if all_seg_sigs else ("", "")
        dominant_sig_count = Counter(all_seg_sigs)[dominant_sig] if all_seg_sigs else 0
        has_strong_dominant_dir = dominant_sig_count >= max(3, int(total_segs * 0.50))
        max_block_dur = max(block_durs, default=0.0)

        if len(blocks) >= 2 and total_segs > 0:
            strip_indices: set[int] = set()
            for blk_idx, (blk_lines, seg_urls, dur) in enumerate(zip(blocks, block_segs, block_durs)):
                if not seg_urls:
                    continue
                sigs = [_url_dir_signature(u) for u in seg_urls]
                hosts = {h for h, _d in sigs}
                is_foreign_host = bool(dominant_host) and all(h and h != dominant_host for h in hosts)
                is_divergent_dir = has_strong_dominant_dir and all(sig != dominant_sig for sig in sigs)
                cond_a = (is_foreign_host or is_divergent_dir) and dur <= 120.0
                is_ad_path = all(bool(_AD_PATH_RE.search(urlsplit(u).path or "")) for u in seg_urls)
                has_dominant_aes_rotation = (
                    not is_foreign_host
                    and not is_divergent_dir
                    and any(
                        ln.strip().startswith("#EXT-X-KEY:")
                        and _parse_hls_attrs(ln.strip()).get("METHOD", "").upper() == "AES-128"
                        for ln in blk_lines
                    )
                )
                is_short_sandwiched = (
                    (0 < blk_idx < len(blocks) - 1)
                    and (dur <= 45.0)
                    and (max_block_dur >= 180.0)
                    and not has_dominant_aes_rotation
                )
                cond_b = is_ad_path or is_short_sandwiched
                if cond_a or cond_b:
                    strip_indices.add(blk_idx)

            if strip_indices:
                stripped_segs = sum(len(block_segs[i]) for i in strip_indices)
                stripped_secs = sum(block_durs[i] for i in strip_indices)
                # Safety guard: NEVER strip if doing so removes > 35% of total playlist segments
                # (for tiny <6-segment playlists, allow stripping only when feature segments remain)
                within_safety_guard = (
                    ((stripped_segs / total_segs) <= 0.35)
                    if total_segs >= 6
                    else (stripped_segs < total_segs)
                )
                if within_safety_guard:
                    # RFC 8216 §4.3.2.4 / §4.3.2.5 / §5.2: preserve active #EXT-X-KEY (including rotation,
                    # METHOD=NONE transitions, and shifted implicit IVs) AND #EXT-X-MAP init segment state
                    # across stripped discontinuity ad blocks onto the first surviving post-ad segment.
                    base_seq = 0
                    active_key_line = ""
                    emitted_key_line = ""
                    active_map_line = ""
                    active_map_key_line = ""
                    emitted_map_line = ""
                    for hln in header_lines:
                        hst = hln.strip()
                        m_seq_h = _MEDIA_SEQ_RE.match(hst)
                        if m_seq_h:
                            try:
                                base_seq = int(m_seq_h.group(1))
                            except ValueError:
                                base_seq = 0
                        elif hst.startswith("#EXT-X-KEY:"):
                            active_key_line = hst
                            emitted_key_line = hst
                        elif hst.startswith("#EXT-X-MAP:"):
                            active_map_line = hst
                            active_map_key_line = active_key_line
                            emitted_map_line = hst

                    kept_body: list[str] = []
                    orig_seg_ord = 0
                    new_seg_ord = 0
                    just_stripped_ad = False
                    preamble_start = 0
                    seg_meta_prefixes = (
                        "#EXTINF:",
                        "#EXT-X-BYTERANGE:",
                        "#EXT-X-PROGRAM-DATE-TIME:",
                        "#EXT-X-BITRATE:",
                        "#EXT-X-GAP",
                    )

                    def _is_ad_owned_tag_uri(tag_line: str, blk_foreign_hosts: set[str]) -> bool:
                        uri_val = _parse_hls_attrs(tag_line).get("URI", "").strip()
                        if not uri_val:
                            return False
                        abs_u = urljoin(base_url, uri_val)
                        sp_u = urlsplit(abs_u)
                        u_host = (sp_u.hostname or "").lower()
                        if u_host and u_host in blk_foreign_hosts:
                            return True
                        return bool(_AD_PATH_RE.search(sp_u.path or ""))

                    for blk_idx, blk in enumerate(blocks):
                        if blk_idx in strip_indices:
                            just_stripped_ad = True
                            blk_foreign_hosts = {
                                _url_dir_signature(u)[0]
                                for u in block_segs[blk_idx]
                                if _url_dir_signature(u)[0] and _url_dir_signature(u)[0] != dominant_host
                            }
                            for ln in blk:
                                st = ln.strip()
                                if st.startswith("#EXT-X-KEY:"):
                                    if not _is_ad_owned_tag_uri(st, blk_foreign_hosts):
                                        active_key_line = st
                                elif st.startswith("#EXT-X-MAP:"):
                                    if not _is_ad_owned_tag_uri(st, blk_foreign_hosts):
                                        active_map_line = st
                                        active_map_key_line = active_key_line
                                elif st and not st.startswith("#"):
                                    orig_seg_ord += 1
                            continue
                        start_offset = 1 if (not kept_body and blk and blk[0].strip() == "#EXT-X-DISCONTINUITY") else 0
                        for ln in blk[start_offset:]:
                            st = ln.strip()
                            if st == "#EXT-X-DISCONTINUITY":
                                kept_body.append(ln)
                                preamble_start = len(kept_body)
                                continue
                            if st.startswith("#EXT-X-KEY:"):
                                active_key_line = st
                                emitted_key_line = st
                                kept_body.append(ln)
                                continue
                            if st.startswith("#EXT-X-MAP:"):
                                active_map_line = st
                                active_map_key_line = active_key_line
                                emitted_map_line = st
                                kept_body.append(ln)
                                continue
                            if st and not st.startswith("#"):
                                orig_seq = base_seq + orig_seg_ord
                                new_seq = base_seq + new_seg_ord
                                orig_seg_ord += 1
                                new_seg_ord += 1

                                desired_key = ""
                                if active_key_line:
                                    key_attrs = _parse_hls_attrs(active_key_line)
                                    method_up = key_attrs.get("METHOD", "").upper()
                                    keyfmt = key_attrs.get("KEYFORMAT", "").strip().lower()
                                    needs_explicit_iv = (
                                        orig_seq != new_seq
                                        and method_up == "AES-128"
                                        and "IV" not in key_attrs
                                        and keyfmt in ("", "identity")
                                    )
                                    desired_key = (
                                        f"{active_key_line.rstrip(',')},IV=0x{orig_seq:032x}"
                                        if needs_explicit_iv
                                        else active_key_line
                                    )

                                existing_key_idx: int | None = None
                                existing_map_idx: int | None = None
                                first_meta_idx = len(kept_body)
                                for pos in range(preamble_start, len(kept_body)):
                                    pst = kept_body[pos].strip()
                                    if pst.startswith("#EXT-X-KEY:"):
                                        existing_key_idx = pos
                                    elif pst.startswith("#EXT-X-MAP:"):
                                        existing_map_idx = pos
                                    elif first_meta_idx == len(kept_body) and pst.startswith(seg_meta_prefixes):
                                        first_meta_idx = pos

                                need_map = bool(active_map_line) and (
                                    emitted_map_line != active_map_line
                                    or (just_stripped_ad and existing_map_idx is None)
                                )
                                need_key = bool(desired_key) and (
                                    emitted_key_line != desired_key
                                    or (just_stripped_ad and existing_key_idx is None)
                                )

                                if need_key and existing_key_idx is not None:
                                    kept_body[existing_key_idx] = desired_key
                                    emitted_key_line = desired_key
                                    need_key = False
                                if need_map and existing_map_idx is not None:
                                    kept_body[existing_map_idx] = active_map_line
                                    emitted_map_line = active_map_line
                                    need_map = False

                                if need_map and need_key:
                                    if _is_encrypted_key_line(active_map_key_line):
                                        to_insert = [desired_key, active_map_line]
                                    else:
                                        to_insert = [active_map_line, desired_key]
                                    kept_body[first_meta_idx:first_meta_idx] = to_insert
                                    emitted_map_line = active_map_line
                                    emitted_key_line = desired_key
                                elif need_map:
                                    map_insert_at = (
                                        existing_key_idx
                                        if (
                                            existing_key_idx is not None
                                            and not _is_encrypted_key_line(active_map_key_line)
                                        )
                                        else first_meta_idx
                                    )
                                    kept_body.insert(map_insert_at, active_map_line)
                                    emitted_map_line = active_map_line
                                elif need_key:
                                    key_insert_at = (
                                        existing_map_idx
                                        if (
                                            existing_map_idx is not None
                                            and _is_encrypted_key_line(active_map_key_line)
                                        )
                                        else first_meta_idx
                                    )
                                    kept_body.insert(key_insert_at, desired_key)
                                    emitted_key_line = desired_key

                                just_stripped_ad = False
                                kept_body.append(ln)
                                preamble_start = len(kept_body)
                                continue
                            kept_body.append(ln)
                    raw_lines = header_lines + kept_body
                    if had_endlist:
                        raw_lines.append("#EXT-X-ENDLIST")
                    if stats_out is not None:
                        stats_out["ads_stripped_segments"] = int(stripped_segs)
                        stats_out["ads_stripped_seconds"] = round(float(stripped_secs), 2)

    is_master = "#EXT-X-STREAM-INF" in text
    out_lines: list[str] = []
    prev_was_stream_inf = False
    cur_key_method = "NONE"
    seen_key_sigs: list[tuple[str, str]] = []
    for ln in raw_lines:
        stripped = ln.strip()
        if not stripped:
            out_lines.append("")
            continue
        if stripped.startswith("#"):
            prev_was_stream_inf = stripped.startswith("#EXT-X-STREAM-INF:")
            is_ext_key = stripped.startswith("#EXT-X-KEY:")
            is_session_key = stripped.startswith("#EXT-X-SESSION-KEY:")
            is_key_tag = is_ext_key or is_session_key
            if is_ext_key:
                k_attrs = _parse_hls_attrs(stripped)
                cur_key_method = k_attrs.get("METHOD", "").upper() or "NONE"
                k_uri_raw = k_attrs.get("URI", "").strip()
                k_abs = urljoin(base_url, k_uri_raw) if k_uri_raw else ""
                k_sig = (cur_key_method, k_abs)
                if not seen_key_sigs or seen_key_sigs[-1] != k_sig:
                    seen_key_sigs.append(k_sig)
            if stripped.startswith("#EXT-X-SESSION-DATA:"):
                out_lines.append(ln)
            elif _URI_ATTR_RE.search(stripped):
                is_media_pl = stripped.startswith(("#EXT-X-MEDIA:", "#EXT-X-I-FRAME-STREAM-INF:"))
                is_init_map = stripped.startswith("#EXT-X-MAP:")

                def _repl(m, _k=is_key_tag, _pl=is_media_pl, _map=is_init_map):
                    abs_u = urljoin(base_url, m.group(1).strip())
                    return f'URI="{_call_sign(abs_u, is_key=_k, is_playlist=_pl, is_init_map=_map)}"'

                out_lines.append(_URI_ATTR_RE.sub(_repl, ln))
            else:
                out_lines.append(ln)
            continue
        abs_seg = urljoin(base_url, stripped)
        is_pl = is_master or prev_was_stream_inf or _is_m3u8_url(abs_seg)
        prev_was_stream_inf = False
        if encrypted_segs_out is not None and not is_pl and cur_key_method not in ("", "NONE"):
            encrypted_segs_out.add(abs_seg)
        out_lines.append(_call_sign(abs_seg, is_key=False, is_playlist=is_pl))
    if stats_out is not None:
        stats_out["aes_key_rotations"] = max(0, len(seen_key_sigs) - 1)
    return "\n".join(out_lines) + "\n", False


def _validate_trusted_proxy(value: str | None) -> str | None:
    """Normalize an opt-in egress proxy from user settings (never from channel data)."""
    text = str(value or "").strip()
    if not text:
        return None
    scheme = urlsplit(text).scheme.lower()
    if scheme not in {"http", "https", "socks5", "socks5h"}:
        raise ValueError("直播代理仅支持 http(s):// 或 socks5(h):// 地址")
    if any(ch in text for ch in "\r\n"):
        raise ValueError("直播代理地址无效")
    if scheme.startswith("socks"):
        try:
            import socks  # noqa: F401  (PySocks backs requests' SOCKS transport)
        except ImportError as exc:
            raise ValueError("SOCKS 代理需要 PySocks 组件，请改用 HTTP 代理或安装完整版") from exc
    return text


class _AudioWavTranscodeSession:
    """Real-time lossless 24-bit PCM WAV streaming pipe via bundled FFmpeg (for .dsf/.dff/.ape etc.)."""

    def __init__(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        http_proxy: str | None = None,
        ffmpeg_exe: str | None = None,
    ) -> None:
        from .live_ffmpeg_bridge import (
            _kill_proc,
            _normalize_ffmpeg_input,
            _track_proc,
            ffmpeg_creationflags,
            resolve_ffmpeg_exe,
        )

        self._kill_proc = _kill_proc
        exe = ffmpeg_exe or resolve_ffmpeg_exe()
        if not exe:
            raise RuntimeError("未找到内置 FFmpeg 组件")
        self._closed = False
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None

        src = _normalize_ffmpeg_input(str(url or "").strip())
        if not src or any(ch in src for ch in ("\r", "\n", "\x00")):
            raise ValueError("Invalid audio transcode input URL")
        scheme = (urlsplit(src).scheme or "").lower()
        is_http = scheme in ("http", "https")
        hdr_args: list[str] = []
        proxy_args: list[str] = []
        if is_http:
            hdr_lines: list[str] = []
            for k, v in (headers or {}).items():
                ks = str(k or "").strip()
                vs = str(v or "").strip()
                if not ks or not vs or "\r" in ks or "\n" in ks or "\r" in vs or "\n" in vs:
                    continue
                if ks.lower() in {"cookie", "referer", "user-agent", "origin", "authorization"}:
                    hdr_lines.append(f"{ks}: {vs}")
            if hdr_lines:
                hdr_args = ["-headers", "\r\n".join(hdr_lines) + "\r\n"]
            p_txt = str(http_proxy or "").strip()
            if p_txt and p_txt.startswith(("http://", "https://")) and not any(c in p_txt for c in "\r\n"):
                proxy_args = ["-http_proxy", p_txt]

        cmd = [
            exe,
            "-hide_banner",
            "-nostdin",
            "-loglevel",
            "error",
            *(["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "3"] if is_http else []),
            *proxy_args,
            *hdr_args,
            "-i",
            src,
            "-vn",
            "-c:a",
            "pcm_s24le",
            "-f",
            "wav",
            "pipe:1",
        ]
        self._cmd = tuple(cmd)
        flags = ffmpeg_creationflags()
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
        self._proc = proc
        try:
            _track_proc(proc)
        except BaseException:
            self.close()
            raise

    @property
    def cmd(self) -> tuple[str, ...]:
        return self._cmd

    def iter_chunks(self, chunk_size: int = 32768) -> Iterator[bytes]:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            while not self._closed:
                data = proc.stdout.read(chunk_size)
                if not data:
                    break
                yield data
        finally:
            self.close()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            proc = self._proc
            self._proc = None
        self._kill_proc(proc)


class _BoundedDaemonRequestPool:
    """Bounded daemon-thread worker pool cleanly drained on shutdown (zero non-daemon exit hangs)."""

    def __init__(self, max_workers: int, *, thread_name_prefix: str) -> None:
        self._max_workers = max(1, int(max_workers))
        self._prefix = str(thread_name_prefix)
        self._lock = threading.Lock()
        self._queue: queue.SimpleQueue[tuple[object, tuple[object, ...]] | None] = queue.SimpleQueue()
        self._threads: set[threading.Thread] = set()
        self._pending_count: int = 0
        self._busy_workers: int = 0
        self._next_id: int = 0
        self._shutdown: bool = False

    def submit(self, fn, *args) -> bool:
        spawn_thread: threading.Thread | None = None
        with self._lock:
            if self._shutdown:
                return False
            self._pending_count += 1
            self._queue.put((fn, args))
            if (
                self._pending_count + self._busy_workers > len(self._threads)
                and len(self._threads) < self._max_workers
            ):
                self._next_id += 1
                spawn_thread = threading.Thread(
                    target=self._worker_loop,
                    name=f"{self._prefix}-{self._next_id}",
                    daemon=True,
                )
                self._threads.add(spawn_thread)
        if spawn_thread is not None:
            spawn_thread.start()
        return True

    def _worker_loop(self) -> None:
        cur = threading.current_thread()
        try:
            while True:
                item = self._queue.get()
                if item is None:
                    return
                fn, args = item
                with self._lock:
                    self._pending_count = max(0, self._pending_count - 1)
                    if self._shutdown:
                        return
                    self._busy_workers += 1
                try:
                    fn(*args)
                except (OSError, ValueError, RuntimeError):
                    pass
                finally:
                    with self._lock:
                        self._busy_workers = max(0, self._busy_workers - 1)
        finally:
            with self._lock:
                self._threads.discard(cur)

    def shutdown(self) -> None:
        with self._lock:
            if self._shutdown:
                return
            self._shutdown = True
            self._pending_count = 0
            while True:
                try:
                    self._queue.get_nowait()
                except queue.Empty:
                    break
            wake_n = max(len(self._threads), self._max_workers) + 1
            for _ in range(wake_n):
                self._queue.put(None)

    def active_threads(self) -> list[threading.Thread]:
        with self._lock:
            return [t for t in self._threads if t.is_alive()]


class _TrackedProxyHTTPServer(ThreadingHTTPServer):
    """Loopback ThreadingHTTPServer with a bounded 32-thread daemon pool and immediate listening socket close."""

    daemon_threads = True
    allow_reuse_address = False
    block_on_close = False
    request_queue_size = _PROXY_REQUEST_QUEUE_SIZE
    disable_nagle_algorithm = True
    max_workers = _PROXY_SERVER_MAX_WORKERS

    def __init__(self, server_address: tuple[str, int], RequestHandlerClass) -> None:
        self._closing = threading.Event()
        self._worker_lock = threading.Lock()
        self._pool_shutdown = False
        self._pending_requests: set[object] = set()
        self._worker_pool = _BoundedDaemonRequestPool(
            max_workers=self.max_workers,
            thread_name_prefix="og-cinema-proxy-worker",
        )
        super().__init__(server_address, RequestHandlerClass)

    def server_bind(self) -> None:
        """Bind loopback socket directly without HTTPServer's blocking socket.getfqdn reverse DNS."""
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host or "127.0.0.1")
        self.server_port = int(port)

    def process_request(self, request, client_address) -> None:
        if self._closing.is_set():
            self.shutdown_request(request)
            return
        try:
            request.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except (OSError, AttributeError):
            pass
        with self._worker_lock:
            if self._closing.is_set() or self._pool_shutdown:
                self.shutdown_request(request)
                return
            self._pending_requests.add(request)
            if not self._worker_pool.submit(self.process_request_thread, request, client_address):
                self._pending_requests.discard(request)
                self.shutdown_request(request)

    def process_request_thread(self, request, client_address) -> None:
        with self._worker_lock:
            self._pending_requests.discard(request)
        if self._closing.is_set():
            self.shutdown_request(request)
            return
        try:
            super().process_request_thread(request, client_address)
        except (OSError, ValueError):
            pass

    def _shutdown_worker_pool(self) -> None:
        with self._worker_lock:
            self._pool_shutdown = True
            pool = self._worker_pool
            pending = list(self._pending_requests)
            self._pending_requests.clear()
        pool.shutdown()
        for req in pending:
            try:
                self.shutdown_request(req)
            except (OSError, ValueError):
                pass

    def close_listening_socket_now(self) -> None:
        """Stop accepting immediately, wake select() (<1ms), signal serve_forever exit, and drain worker pool."""
        was_closing = self._closing.is_set()
        self._closing.set()
        try:
            self._BaseServer__shutdown_request = True
        except AttributeError:
            pass
        if not was_closing:
            try:
                addr = getattr(self, "server_address", None)
                if addr and len(addr) >= 2 and addr[1]:
                    w = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    w.setblocking(False)
                    try:
                        w.connect_ex((addr[0], addr[1]))
                    finally:
                        w.close()
            except OSError:
                pass
        try:
            self.server_close()
        except OSError:
            pass
        self._shutdown_worker_pool()

    def serve_forever(self, poll_interval: float = 0.01) -> None:
        try:
            super().serve_forever(poll_interval=poll_interval)
        except (OSError, ValueError):
            if not self._closing.is_set():
                raise
        finally:
            try:
                self._BaseServer__is_shut_down.set()
            except AttributeError:
                pass

    def active_worker_threads(self) -> list[threading.Thread]:
        pool = getattr(self, "_worker_pool", None)
        if pool is None:
            return []
        return pool.active_threads()


class LocalCinemaProxy:
    """Loopback HTTP server proxying HLS manifests, AES-128 keys, TS chunks & Range MP4 streams."""

    def __init__(self) -> None:
        self._secret = secrets.token_bytes(32)
        self._lock = threading.Lock()
        self._streams: dict[str, _RegisteredStream] = {}
        self._pinned_roots: set[str] = set()
        self._pin_counts: dict[str, int] = {}
        self._pin_generations: dict[str, int] = {}
        self._pin_gen: int = 0
        self._access_seq: int = 0
        self._remux_sessions: set[object] = set()
        self._active_client_sockets: dict[str, set[socket.socket]] = {}
        self._keepalive_client_sockets: dict[str, set[socket.socket]] = {}
        self._sock_last_token: dict[socket.socket, str] = {}
        self._all_client_sockets: set[socket.socket] = set()
        self._active_upstream_resps: dict[str, set[object]] = {}
        self._inflight_upstream_sockets: set[object] = set()
        self._inflight_upstream_by_token: dict[str, set[object]] = {}
        self._prefetch_futures_by_token: dict[str, set[object]] = {}
        self._prefetch_resps_by_token: dict[str, set[object]] = {}
        self._prefetch_socks_by_token: dict[str, set[object]] = {}
        self._burst_pending_by_root: dict[str, int] = {}
        self._burst_deferred_by_root: dict[str, list[tuple[_RegisteredStream, list[str], int]]] = {}
        self._active_stream_root: str = ""
        self._active_remux_by_token: dict[str, set[object]] = {}
        self._server: _TrackedProxyHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._draining_servers: set[_TrackedProxyHTTPServer] = set()
        self._draining_threads: set[threading.Thread] = set()
        self._draining_pools: set[ThreadPoolExecutor] = set()
        self._stopping: bool = False
        self.port: int = 0
        # Pooled sessions are separated by proxy URL and egress policy to preserve TLS connections safely.
        self._sessions: dict[tuple[str, bool, bool], requests.Session] = {}
        # Manifest/key cache + lookahead TS segment / MP4 header prefetcher for zero-stutter HLS/MP4 playback
        self._meta_cache = _BoundedByteCache(max_entries=48, max_bytes=4 * 1024 * 1024)
        self._seg_cache = _BoundedByteCache(max_entries=16, max_bytes=32 * 1024 * 1024)
        # Cached direct-MP4 512 KB header range metadata keyed by "<token>|<url>":
        # (total_size_or_None, accept_ranges, is_complete_file)
        self._mp4_header_meta: dict[str, tuple[int | None, bool, bool]] = {}
        # Live sliding-window manifests must NEVER be served from RAM: remember their keys
        # so a URL that once returned a live media playlist can never hit the meta cache again.
        self._live_meta_keys: OrderedDict[str, None] = OrderedDict()
        self._prefetch_inflight: set[str] = set()
        self._burst_pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="og-hls-burst")
        self._prefetch_pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="og-hls-prefetch")
        self._prefetch_pool_shutdown: bool = False
        self._seg_hits = 0
        self._seg_misses = 0
        self._meta_hits = 0
        self._bw_samples: deque[tuple[float, int]] = deque()
        self._bw_samples_total: int = 0
        self._bw_batch_tls = threading.local()

    def _commit_recorded_bytes(self, nbytes: int, reg: _RegisteredStream | None, now: float) -> None:
        if nbytes <= 0:
            return
        with self._lock:
            self._bw_samples.append((now, nbytes))
            self._bw_samples_total += nbytes
            cutoff = now - 3.5
            while self._bw_samples and self._bw_samples[0][0] < cutoff:
                _ts, old_b = self._bw_samples.popleft()
                self._bw_samples_total = max(0, self._bw_samples_total - old_b)
            if reg is not None:
                reg.last_bytes_ts = now
                reg._bw_window.append((now, nbytes))
                reg._bw_window_total += nbytes
                win_cutoff = now - 8.0
                while reg._bw_window and reg._bw_window[0][0] < win_cutoff:
                    _ts, old_b = reg._bw_window.popleft()
                    reg._bw_window_total = max(0, reg._bw_window_total - old_b)
                tot_b = reg._bw_window_total
                if len(reg._bw_window) >= 2:
                    span = max(1.0, now - reg._bw_window[0][0])
                elif reg.target_duration > 0:
                    span = max(1.0, float(reg.target_duration))
                else:
                    span = 2.0
                if tot_b > 0:
                    bps = int((tot_b * 8) / span)
                    reg.measured_bitrate_bps = bps
                    if reg.root_token:
                        root_reg = self._streams.get(reg.root_token)
                        if root_reg is not None:
                            root_reg.measured_bitrate_bps = bps
                            root_reg.last_bytes_ts = now

    def _flush_recorded_bytes(self, reg: _RegisteredStream | None = None) -> None:
        batches: dict[int, list[object]] | None = getattr(self._bw_batch_tls, "batches", None)
        if not batches:
            return
        now = time.monotonic()
        if reg is not None:
            entry = batches.pop(id(reg), None)
            if entry is not None:
                pending = int(entry[1])
                if pending > 0:
                    self._commit_recorded_bytes(pending, reg, now)
            return
        items = list(batches.values())
        batches.clear()
        for target_reg, pending_raw, _started in items:
            pending = int(pending_raw)
            if pending > 0:
                self._commit_recorded_bytes(pending, target_reg, now)

    def _record_bytes(self, nbytes: int, reg: _RegisteredStream | None = None, *, flush: bool = False) -> None:
        if nbytes <= 0 and not flush:
            return
        now = time.monotonic()
        if reg is not None and nbytes > 0:
            reg.last_bytes_ts = now
        batches: dict[int, list[object]] | None = getattr(self._bw_batch_tls, "batches", None)
        if batches is None:
            batches = {}
            self._bw_batch_tls.batches = batches
        key = id(reg) if reg is not None else 0
        entry = batches.get(key)
        if entry is None:
            if nbytes <= 0:
                return
            entry = [reg, int(nbytes), now]
            batches[key] = entry
        else:
            entry[1] = int(entry[1]) + max(0, int(nbytes))
        pending = int(entry[1])
        batch_start = float(entry[2])
        if flush or pending >= _BW_BATCH_BYTES or (now - batch_start) >= _BW_BATCH_INTERVAL_SEC:
            batches.pop(key, None)
            self._commit_recorded_bytes(pending, reg, now)

    @staticmethod
    def _drain_small_206_and_release(
        resp: requests.Response | None,
        *,
        max_drain_bytes: int = _MAX_206_DRAIN_BYTES,
    ) -> bool:
        """Drain tiny unread HTTP 206 bodies to EOF before release_conn() so warm TLS sockets return to pool."""
        if resp is None or getattr(resp, "status_code", None) != 206:
            return False
        raw = getattr(resp, "raw", None)
        if raw is None:
            return False
        rem = getattr(raw, "length_remaining", None)
        if isinstance(rem, int) and rem > max_drain_bytes:
            return False
        drained = 0
        reached_eof = False
        try:
            while drained <= max_drain_bytes:
                step = min(8192, max_drain_bytes - drained + 1)
                chunk = raw.read(step, decode_content=False)
                if not chunk:
                    reached_eof = True
                    break
                drained += len(chunk)
        except (OSError, ValueError, requests.RequestException, AttributeError, TypeError):
            return False
        if not reached_eof:
            return False
        try:
            resp._content_consumed = True
        except AttributeError:
            pass
        release_conn = getattr(raw, "release_conn", None)
        if callable(release_conn):
            try:
                release_conn()
            except (OSError, ValueError, RuntimeError, AttributeError):
                pass
        return True

    def has_recent_stream_activity(self, proxy_url: str, *, max_age_sec: float = 4.5) -> bool:
        """Return True if *proxy_url*'s stream recently received HTTP 200 or forwarded media bytes."""
        tok = self._extract_token(proxy_url)
        if not tok:
            return False
        now = time.monotonic()
        with self._lock:
            reg = self._streams.get(tok)
            if reg is None or reg.cancelled:
                return False
            root = self._streams.get(reg.root_token) if reg.root_token else reg
            target = root if root is not None else reg
            if target.last_bytes_ts > 0.0 and (now - target.last_bytes_ts) <= max_age_sec:
                return True
            if reg.last_bytes_ts > 0.0 and (now - reg.last_bytes_ts) <= max_age_sec:
                return True
            if target.manifest_http_status in (200, 206) and (now - target.last_access_ts) <= max_age_sec:
                return True
            return False

    def stats(self) -> dict[str, int]:
        now = time.monotonic()
        with self._lock:
            cutoff = now - 3.5
            while self._bw_samples and self._bw_samples[0][0] < cutoff:
                _ts, old_b = self._bw_samples.popleft()
                self._bw_samples_total = max(0, self._bw_samples_total - old_b)
            tot_b = self._bw_samples_total
            span = max(0.5, (now - self._bw_samples[0][0]) if self._bw_samples else 1.0)
            speed_bps = int(tot_b / span) if tot_b > 0 else 0
            return {
                "seg_hits": self._seg_hits,
                "seg_misses": self._seg_misses,
                "meta_hits": self._meta_hits,
                "speed_bps": speed_bps,
            }

    def _stream_cache_ttl(self, reg: _RegisteredStream) -> float:
        """Return 600s cache TTL for prewarmed or pinned streams (survives 85%->100% of 45m episodes); 120s otherwise."""
        with self._lock:
            if reg.is_prewarm or reg.was_prewarmed:
                return _PREWARM_CACHE_TTL
            root = reg.root_token or reg.token
            if root in self._pinned_roots or reg.token in self._pinned_roots:
                return _PREWARM_CACHE_TTL
            if root != reg.token:
                root_reg = self._streams.get(root)
                if root_reg is not None and (root_reg.is_prewarm or root_reg.was_prewarmed):
                    return _PREWARM_CACHE_TTL
        return _DEFAULT_CACHE_TTL

    def _discard_token_caches(self, tokens: Iterable[str]) -> None:
        prefixes = [f"{t}|" for t in tokens if t]
        if not prefixes:
            return
        for pref in prefixes:
            self._meta_cache.discard_prefix(pref)
            self._seg_cache.discard_prefix(pref)
        with self._lock:
            if self._mp4_header_meta:
                for mk in list(self._mp4_header_meta.keys()):
                    if any(mk.startswith(pref) for pref in prefixes):
                        self._mp4_header_meta.pop(mk, None)

    def trim_caches(self) -> None:
        """Release prefetched TS segment memory when Cinema playback is paused or backgrounded."""
        with self._lock:
            self._prefetch_inflight.clear()
            self._burst_pending_by_root.clear()
            self._burst_deferred_by_root.clear()
            self._mp4_header_meta.clear()
        self._seg_cache.clear()

    @property
    def running(self) -> bool:
        return self._server is not None and self.port > 0

    @contextmanager
    def _upstream_request_ctx(
        self,
        token: str,
        *,
        is_prefetch: bool = False,
        prefetch_gen: int | None = None,
    ):
        prev_proxy = getattr(_UPSTREAM_CTX, "proxy", None)
        prev_token = getattr(_UPSTREAM_CTX, "token", "")
        prev_prefetch = getattr(_UPSTREAM_CTX, "is_prefetch", False)
        prev_gen = getattr(_UPSTREAM_CTX, "prefetch_gen", None)
        _UPSTREAM_CTX.proxy = self
        _UPSTREAM_CTX.token = str(token or "")
        _UPSTREAM_CTX.is_prefetch = bool(is_prefetch)
        _UPSTREAM_CTX.prefetch_gen = prefetch_gen
        try:
            yield
        finally:
            _UPSTREAM_CTX.proxy = prev_proxy
            _UPSTREAM_CTX.token = prev_token
            _UPSTREAM_CTX.is_prefetch = prev_prefetch
            _UPSTREAM_CTX.prefetch_gen = prev_gen

    def _get_http_session(
        self,
        proxy_url: str | None,
        *,
        public_only: bool = False,
        trusted_proxy: str | None = None,
    ) -> requests.Session:
        if public_only and proxy_url:
            # A remote proxy performs its own DNS and cannot be pinned here.
            raise ValueError("public_only streams do not support proxy URLs")
        key = (str(proxy_url or trusted_proxy or ""), bool(public_only), bool(trusted_proxy))
        with self._lock:
            sess = self._sessions.get(key)
            if sess is None:
                pref = weakref.ref(self)
                if public_only and trusted_proxy:
                    sess = _PublicProxiedSession(trusted_proxy)
                    adapter = _TrackedHTTPAdapter(
                        proxy_ref=pref,
                        pool_connections=_HTTP_POOL_CONNECTIONS,
                        pool_maxsize=_HTTP_POOL_MAXSIZE,
                    )
                elif public_only:
                    sess = _PublicSession()
                    adapter = _PublicHTTPAdapter(
                        proxy_ref=pref,
                        pool_connections=_HTTP_POOL_CONNECTIONS,
                        pool_maxsize=_HTTP_POOL_MAXSIZE,
                    )
                else:
                    sess = _SafeProxySession()
                    adapter = _TrackedHTTPAdapter(
                        proxy_ref=pref,
                        pool_connections=_HTTP_POOL_CONNECTIONS,
                        pool_maxsize=_HTTP_POOL_MAXSIZE,
                    )
                sess.trust_env = False
                sess.mount("http://", adapter)
                sess.mount("https://", adapter)
                if proxy_url:
                    sess.proxies = {"http": proxy_url, "https": proxy_url}
                self._sessions[key] = sess
            return sess

    def _mark_live_manifest(self, reg: _RegisteredStream, ckey: str) -> None:
        """A live sliding-window manifest was served: ban this key from the meta cache forever."""
        reg.is_live = True
        self._meta_cache.discard(ckey)
        root_ckey = ""
        if reg.root_token and "|" in ckey:
            root_ckey = f"{reg.root_token}|{ckey.split('|', 1)[1]}"
            self._meta_cache.discard(root_ckey)
        with self._lock:
            if reg.root_token:
                root_reg = self._streams.get(reg.root_token)
                if root_reg is not None:
                    root_reg.is_live = True
            self._live_meta_keys[ckey] = None
            self._live_meta_keys.move_to_end(ckey)
            if root_ckey and root_ckey != ckey:
                self._live_meta_keys[root_ckey] = None
                self._live_meta_keys.move_to_end(root_ckey)
            while len(self._live_meta_keys) > 512:
                self._live_meta_keys.popitem(last=False)

    @staticmethod
    def _cancel_future_quietly(fut: object) -> None:
        try:
            fut.cancel()
        except (RuntimeError, AttributeError, TypeError):
            if _log.isEnabledFor(logging.DEBUG):
                _log.debug("cancel prefetch future skipped", exc_info=True)

    @staticmethod
    def _abort_socket(sock: object | None) -> None:
        if sock is None:
            return
        inner = getattr(sock, "socket", None)
        if inner is not None and inner is not sock and hasattr(inner, "close"):
            LocalCinemaProxy._abort_socket(inner)
        is_ssl = isinstance(sock, ssl.SSLSocket)
        try:
            if is_ssl:
                socket.socket.shutdown(sock, socket.SHUT_RDWR)
            else:
                sock.shutdown(socket.SHUT_RDWR)
        except (OSError, ValueError, AttributeError, TypeError):
            if _log.isEnabledFor(logging.DEBUG):
                _log.debug("abort socket shutdown skipped", exc_info=True)
        try:
            if not is_ssl:
                sock.close()
        except (OSError, ValueError, AttributeError, TypeError):
            if _log.isEnabledFor(logging.DEBUG):
                _log.debug("abort socket close skipped", exc_info=True)
        try:
            if hasattr(sock, "fileno") and sock.fileno() != -1:
                if is_ssl:
                    socket.socket._real_close(sock)
                elif hasattr(sock, "_real_close"):
                    sock._real_close()
        except (OSError, ValueError, AttributeError, TypeError):
            if _log.isEnabledFor(logging.DEBUG):
                _log.debug("abort socket _real_close skipped", exc_info=True)

    @classmethod
    def _abort_unique_sockets(cls, socks: list[object]) -> None:
        seen: set[int] = set()
        for s in socks:
            if s is None:
                continue
            sid = id(s)
            if sid in seen:
                continue
            seen.add(sid)
            cls._abort_socket(s)

    @classmethod
    def _abort_upstream_response(cls, resp: object | None) -> None:
        if resp is None:
            return
        socks: list[object] = []
        raw = getattr(resp, "raw", None)
        if raw is not None:
            fp = getattr(raw, "_fp", None)
            if fp is not None:
                inner_fp = getattr(fp, "fp", None)
                raw_io = getattr(inner_fp, "raw", None) if inner_fp is not None else getattr(fp, "raw", None)
                s = getattr(raw_io, "_sock", None)
                if s is not None:
                    socks.append(s)
            conn = getattr(raw, "_connection", None) or getattr(raw, "connection", None)
            cs = getattr(conn, "sock", None) if conn is not None else None
            if cs is not None and cs not in socks:
                socks.append(cs)
        for s in socks:
            cls._abort_socket(s)
        if not socks:
            try:
                resp.close()
            except (OSError, ValueError, requests.RequestException, AttributeError):
                pass

    def _is_token_or_proxy_cancelled(self, token: str = "") -> bool:
        is_prefetch = bool(getattr(_UPSTREAM_CTX, "is_prefetch", False))
        expected_gen = getattr(_UPSTREAM_CTX, "prefetch_gen", None)
        with self._lock:
            if self._stopping:
                return True
            if token:
                reg = self._streams.get(token)
                if reg is None or reg.cancelled:
                    return True
                if is_prefetch and expected_gen is not None and reg.prefetch_gen != expected_gen:
                    return True
                if reg.root_token:
                    root_reg = self._streams.get(reg.root_token)
                    if root_reg is not None and root_reg.cancelled:
                        return True
            return False

    def _register_inflight_upstream_socket(self, sock: object | None, token: str = "") -> bool:
        if sock is None:
            return False
        tok = str(token or getattr(_UPSTREAM_CTX, "token", "") or "")
        is_prefetch = bool(getattr(_UPSTREAM_CTX, "is_prefetch", False))
        expected_gen = getattr(_UPSTREAM_CTX, "prefetch_gen", None)
        with self._lock:
            if self._stopping:
                return False
            if tok:
                reg = self._streams.get(tok)
                if reg is None or reg.cancelled:
                    return False
                if is_prefetch and expected_gen is not None and reg.prefetch_gen != expected_gen:
                    return False
                if reg.root_token:
                    root_reg = self._streams.get(reg.root_token)
                    if root_reg is not None and root_reg.cancelled:
                        return False
                self._inflight_upstream_by_token.setdefault(tok, set()).add(sock)
                if is_prefetch:
                    self._prefetch_socks_by_token.setdefault(tok, set()).add(sock)
            self._inflight_upstream_sockets.add(sock)
            return True

    def _unregister_inflight_upstream_socket(self, sock: object | None, token: str = "") -> None:
        if sock is None:
            return
        with self._lock:
            self._inflight_upstream_sockets.discard(sock)
            if token:
                bucket = self._inflight_upstream_by_token.get(token)
                if bucket is not None:
                    bucket.discard(sock)
                    if not bucket:
                        self._inflight_upstream_by_token.pop(token, None)
                pbucket = self._prefetch_socks_by_token.get(token)
                if pbucket is not None:
                    pbucket.discard(sock)
                    if not pbucket:
                        self._prefetch_socks_by_token.pop(token, None)
            for tok_k, bucket in list(self._inflight_upstream_by_token.items()):
                if sock in bucket:
                    bucket.discard(sock)
                    if not bucket:
                        self._inflight_upstream_by_token.pop(tok_k, None)
            for tok_k, pbucket in list(self._prefetch_socks_by_token.items()):
                if sock in pbucket:
                    pbucket.discard(sock)
                    if not pbucket:
                        self._prefetch_socks_by_token.pop(tok_k, None)

    def _is_handler_server_active(self, handler: object | None) -> bool:
        srv = getattr(handler, "server", None)
        if srv is not None:
            return self._server is srv and not self._stopping
        return self._server is not None and not self._stopping

    def _register_handler_socket(self, sock: socket.socket | None, server: object | None = None) -> bool:
        if sock is None:
            return False
        with self._lock:
            if self._server is None or self._stopping:
                return False
            if server is not None and self._server is not server:
                return False
            self._all_client_sockets.add(sock)
            return True

    def _unregister_handler_socket(self, sock: socket.socket | None) -> None:
        if sock is None:
            return
        with self._lock:
            self._all_client_sockets.discard(sock)
            prev_tok = self._sock_last_token.pop(sock, None)
            if prev_tok:
                kb = self._keepalive_client_sockets.get(prev_tok)
                if kb is not None:
                    kb.discard(sock)
                    if not kb:
                        self._keepalive_client_sockets.pop(prev_tok, None)

    def _pop_keepalive_sockets_locked(self, token: str) -> list[object]:
        ksocks = self._keepalive_client_sockets.pop(token, None)
        if not ksocks:
            return []
        out = list(ksocks)
        for s in out:
            if self._sock_last_token.get(s) == token:
                self._sock_last_token.pop(s, None)
        return out

    def _register_client_socket(
        self,
        token: str,
        sock: socket.socket | None,
        server: object | None = None,
    ) -> bool:
        if not token or sock is None:
            return False
        with self._lock:
            if self._server is None or self._stopping:
                return False
            if server is not None and self._server is not server:
                return False
            reg = self._streams.get(token)
            if reg is None or reg.cancelled:
                return False
            if reg.root_token:
                root_reg = self._streams.get(reg.root_token)
                if root_reg is not None and root_reg.cancelled:
                    return False
            prev_tok = self._sock_last_token.get(sock)
            if prev_tok and prev_tok != token:
                old_kb = self._keepalive_client_sockets.get(prev_tok)
                if old_kb is not None:
                    old_kb.discard(sock)
                    if not old_kb:
                        self._keepalive_client_sockets.pop(prev_tok, None)
            self._sock_last_token[sock] = token
            self._keepalive_client_sockets.setdefault(token, set()).add(sock)
            self._active_client_sockets.setdefault(token, set()).add(sock)
            return True

    def _unregister_client_socket(self, token: str, sock: socket.socket | None) -> None:
        if not token or sock is None:
            return
        with self._lock:
            bucket = self._active_client_sockets.get(token)
            if bucket is not None:
                bucket.discard(sock)
                if not bucket:
                    self._active_client_sockets.pop(token, None)

    def _register_upstream_resp(
        self,
        token: str,
        resp: object | None,
        *,
        is_prefetch: bool = False,
        prefetch_gen: int | None = None,
    ) -> bool:
        if not token or resp is None:
            return False
        with self._lock:
            if self._stopping:
                return False
            reg = self._streams.get(token)
            if reg is None or reg.cancelled:
                return False
            if is_prefetch and prefetch_gen is not None and reg.prefetch_gen != prefetch_gen:
                return False
            if reg.root_token:
                root_reg = self._streams.get(reg.root_token)
                if root_reg is not None and root_reg.cancelled:
                    return False
            self._active_upstream_resps.setdefault(token, set()).add(resp)
            if is_prefetch:
                self._prefetch_resps_by_token.setdefault(token, set()).add(resp)
            return True

    def _unregister_upstream_resp(self, token: str, resp: object | None) -> None:
        if not token or resp is None:
            return
        with self._lock:
            bucket = self._active_upstream_resps.get(token)
            if bucket is not None:
                bucket.discard(resp)
                if not bucket:
                    self._active_upstream_resps.pop(token, None)
            pbucket = self._prefetch_resps_by_token.get(token)
            if pbucket is not None:
                pbucket.discard(resp)
                if not pbucket:
                    self._prefetch_resps_by_token.pop(token, None)

    def _track_prefetch_future(self, token: str, fut: object | None) -> None:
        if not token or fut is None or not hasattr(fut, "cancel"):
            return
        with self._lock:
            if self._stopping:
                self._cancel_future_quietly(fut)
                return
            self._prefetch_futures_by_token.setdefault(token, set()).add(fut)
        add_cb = getattr(fut, "add_done_callback", None)
        if callable(add_cb):
            def _cleanup(f, tok=token) -> None:
                with self._lock:
                    bucket = self._prefetch_futures_by_token.get(tok)
                    if bucket is not None:
                        bucket.discard(f)
                        if not bucket:
                            self._prefetch_futures_by_token.pop(tok, None)

            try:
                add_cb(_cleanup)
            except (RuntimeError, AttributeError, TypeError):
                if _log.isEnabledFor(logging.DEBUG):
                    _log.debug("attach prefetch future cleanup callback failed", exc_info=True)

    def _pop_prefetch_resources_locked(
        self,
        tokens: Iterable[str],
        *,
        bump_gen: bool = True,
    ) -> tuple[list[object], list[object], list[object]]:
        tok_set = {str(t) for t in tokens if t}
        if not tok_set:
            return [], [], []
        roots: set[str] = set()
        futures: list[object] = []
        socks: list[object] = []
        resps: list[object] = []
        for tok in tok_set:
            reg = self._streams.get(tok)
            if reg is not None:
                if bump_gen:
                    reg.prefetch_gen += 1
                roots.add(reg.root_token or tok)
            else:
                roots.add(tok)
            futures.extend(self._prefetch_futures_by_token.pop(tok, ()))
            psocks = self._prefetch_socks_by_token.pop(tok, ())
            if psocks:
                all_tok_socks = self._inflight_upstream_by_token.get(tok)
                for s in psocks:
                    self._inflight_upstream_sockets.discard(s)
                    if all_tok_socks is not None:
                        all_tok_socks.discard(s)
                    socks.append(s)
                if all_tok_socks is not None and not all_tok_socks:
                    self._inflight_upstream_by_token.pop(tok, None)
            presps = self._prefetch_resps_by_token.pop(tok, ())
            if presps:
                all_tok_resps = self._active_upstream_resps.get(tok)
                for r in presps:
                    if all_tok_resps is not None:
                        all_tok_resps.discard(r)
                    resps.append(r)
                if all_tok_resps is not None and not all_tok_resps:
                    self._active_upstream_resps.pop(tok, None)
        for r_tok in roots:
            self._burst_pending_by_root.pop(r_tok, None)
            self._burst_deferred_by_root.pop(r_tok, None)
        if self._prefetch_inflight:
            for ckey in list(self._prefetch_inflight):
                prefix = ckey.split("|", 1)[0]
                if prefix in tok_set:
                    self._prefetch_inflight.discard(ckey)
        return futures, socks, resps

    def _abort_prefetch_resources(
        self,
        futures: list[object],
        socks: list[object],
        resps: list[object],
    ) -> None:
        for fut in futures:
            self._cancel_future_quietly(fut)
        if socks:
            self._abort_unique_sockets(socks)
        for resp in resps:
            self._abort_upstream_response(resp)

    def abort_superseded_prefetches(
        self,
        keep_token_or_url: str = "",
        *,
        preserve_pinned: bool = False,
    ) -> int:
        """Immediately cancel queued futures & abort active upstream prefetch sockets of superseded streams."""
        raw = str(keep_token_or_url or "").strip()
        keep_tok = self._extract_token(raw) if raw else ""
        with self._lock:
            keep_reg = self._streams.get(keep_tok) if keep_tok else None
            keep_root = (keep_reg.root_token or keep_tok) if keep_reg is not None else keep_tok
            protected_roots: set[str] = set()
            if keep_root:
                protected_roots.add(keep_root)
            if preserve_pinned:
                protected_roots.update(self._pinned_roots)
            superseded_tokens: set[str] = set()
            candidate_tokens = (
                set(self._streams.keys())
                | set(self._prefetch_futures_by_token.keys())
                | set(self._prefetch_socks_by_token.keys())
                | set(self._prefetch_resps_by_token.keys())
                | set(self._burst_pending_by_root.keys())
                | set(self._burst_deferred_by_root.keys())
            )
            for tok in candidate_tokens:
                reg = self._streams.get(tok)
                r_root = (reg.root_token or tok) if reg is not None else tok
                if r_root in protected_roots or tok in protected_roots:
                    continue
                superseded_tokens.add(tok)
            futures, socks, resps = self._pop_prefetch_resources_locked(superseded_tokens, bump_gen=True)
        self._abort_prefetch_resources(futures, socks, resps)
        return len(superseded_tokens)

    def _register_remux_session(self, token: str, session: object) -> bool:
        with self._lock:
            if self._stopping:
                return False
            reg = self._streams.get(token)
            if reg is None or reg.cancelled:
                return False
            if reg.root_token:
                root_reg = self._streams.get(reg.root_token)
                if root_reg is not None and root_reg.cancelled:
                    return False
            self._remux_sessions.add(session)
            self._active_remux_by_token.setdefault(token, set()).add(session)
            return True

    def _unregister_remux_session(self, token: str, session: object) -> None:
        with self._lock:
            self._remux_sessions.discard(session)
            bucket = self._active_remux_by_token.get(token)
            if bucket is not None:
                bucket.discard(session)
                if not bucket:
                    self._active_remux_by_token.pop(token, None)

    def _resolve_tree_tokens_locked(self, token: str) -> set[str]:
        target_reg = self._streams.get(token)
        root = (target_reg.root_token or token) if target_reg is not None else token
        tree = {token, root}
        for tok, reg in self._streams.items():
            if tok == root or reg.root_token == root:
                tree.add(tok)
        return tree

    def _clear_pin_locked(self, token: str) -> None:
        if not token:
            return
        self._pinned_roots.discard(token)
        self._pin_counts.pop(token, None)
        self._pin_generations.pop(token, None)

    def pin_generation(self, token_or_url: str = "") -> int:
        """Return the current monotonic pin generation globally or for a specific stream root (0 if unpinned)."""
        raw = str(token_or_url or "").strip()
        with self._lock:
            if not raw:
                return int(self._pin_gen)
            token = self._extract_token(raw)
            if not token:
                return 0
            reg = self._streams.get(token)
            root = (reg.root_token or token) if reg is not None else token
            return int(self._pin_generations.get(root, 0))

    def stream_pin_count(self, token_or_url: str) -> int:
        """Return the active pin refcount for a stream root."""
        token = self._extract_token(token_or_url)
        if not token:
            return 0
        with self._lock:
            reg = self._streams.get(token)
            root = (reg.root_token or token) if reg is not None else token
            return int(self._pin_counts.get(root, 0))

    def pin_stream(self, token_or_url: str) -> str:
        """Pin a live stream root with refcount + monotonic generation protection against capacity eviction."""
        token = self._extract_token(token_or_url)
        if not token:
            return ""
        was_prewarm = False
        with self._lock:
            reg = self._streams.get(token)
            if reg is None or reg.cancelled:
                return ""
            root = reg.root_token or token
            root_reg = self._streams.get(root)
            if root_reg is not None and root_reg.cancelled:
                return ""
            was_prewarm = bool(reg.is_prewarm or (root_reg is not None and root_reg.is_prewarm))
            self._pin_gen += 1
            gen = self._pin_gen
            self._pin_counts[root] = self._pin_counts.get(root, 0) + 1
            self._pin_generations[root] = gen
            self._pinned_roots.add(root)
            self._active_stream_root = root
            now = time.monotonic()
            self._access_seq += 1
            seq = self._access_seq
            for tok in self._resolve_tree_tokens_locked(root):
                t_reg = self._streams.get(tok)
                if t_reg is not None:
                    t_reg.last_access_ts = now
                    t_reg.access_seq = seq
                    t_reg.pin_gen = gen
                    t_reg.is_prewarm = False
        if was_prewarm:
            self.abort_superseded_prefetches(root, preserve_pinned=True)
        return root

    def unpin_stream(
        self,
        token_or_url: str,
        *,
        generation: int | None = None,
        force: bool = False,
    ) -> bool:
        """Decrement pin refcount (ignoring stale generations). Returns True when the root is fully unpinned."""
        token = self._extract_token(token_or_url)
        if not token:
            return False
        with self._lock:
            reg = self._streams.get(token)
            root = (reg.root_token or token) if reg is not None else token
            cur_gen = self._pin_generations.get(root, 0)
            if generation is not None:
                if cur_gen == 0 or int(generation) < cur_gen:
                    return False
            if force:
                self._clear_pin_locked(root)
                self._clear_pin_locked(token)
                return True
            cur_cnt = self._pin_counts.get(root, 0)
            if cur_cnt <= 1:
                self._clear_pin_locked(root)
                self._clear_pin_locked(token)
                return True
            self._pin_counts[root] = cur_cnt - 1
            self._pinned_roots.add(root)
            return False

    def cancel_stream(self, token_or_url: str = "") -> None:
        """Mark stream root & all child tokens cancelled and immediately abort active sockets (<1ms)."""
        raw = str(token_or_url or "").strip()
        if not raw:
            self.cancel_all_streams()
            return
        token = self._extract_token(raw)
        if not token:
            return
        with self._lock:
            tree = self._resolve_tree_tokens_locked(token)
            client_socks: list[object] = []
            inflight_socks: list[object] = []
            up_resps: list[object] = []
            remux_list: list[object] = []
            prefetch_futs, prefetch_socks, prefetch_resps = self._pop_prefetch_resources_locked(
                tree, bump_gen=False
            )
            inflight_socks.extend(prefetch_socks)
            up_resps.extend(prefetch_resps)
            for tok in tree:
                self._clear_pin_locked(tok)
                reg = self._streams.get(tok)
                if reg is not None:
                    reg.cancelled = True
                    reg.prefetch_gen += 1
                client_socks.extend(self._active_client_sockets.pop(tok, ()))
                client_socks.extend(self._pop_keepalive_sockets_locked(tok))
                up_resps.extend(self._active_upstream_resps.pop(tok, ()))
                tok_inflight = self._inflight_upstream_by_token.pop(tok, ())
                for s in tok_inflight:
                    self._inflight_upstream_sockets.discard(s)
                    inflight_socks.append(s)
                tok_remux = self._active_remux_by_token.pop(tok, ())
                for rmx in tok_remux:
                    self._remux_sessions.discard(rmx)
                    remux_list.append(rmx)
        for fut in prefetch_futs:
            self._cancel_future_quietly(fut)
        self._discard_token_caches(tree)
        self._abort_unique_sockets(client_socks + inflight_socks)
        for resp in up_resps:
            self._abort_upstream_response(resp)
        for rmx in remux_list:
            try:
                rmx.close()
            except (OSError, RuntimeError, ValueError):
                _log.debug("close remux session failed during cancel_stream", exc_info=True)

    def abort_stream_sockets(self, token_or_url: str, *, cancel_stream: bool = True) -> None:
        """Abort active sockets & remux sessions across the root_token tree.

        When ``cancel_stream=False`` (e.g. live timeshift switch on the same stream), sockets are aborted
        and ``prefetch_gen`` is bumped without setting ``reg.cancelled = True`` so immediate follow-up
        requests do not receive HTTP 410 Stream cancelled.
        """
        token = self._extract_token(token_or_url)
        if not token:
            return
        with self._lock:
            tree = self._resolve_tree_tokens_locked(token)
            client_socks: list[object] = []
            inflight_socks: list[object] = []
            up_resps: list[object] = []
            remux_list: list[object] = []
            prefetch_futs, prefetch_socks, prefetch_resps = self._pop_prefetch_resources_locked(
                tree, bump_gen=False
            )
            inflight_socks.extend(prefetch_socks)
            up_resps.extend(prefetch_resps)
            for tok in tree:
                if cancel_stream:
                    self._clear_pin_locked(tok)
                reg = self._streams.get(tok)
                if reg is not None:
                    if cancel_stream:
                        reg.cancelled = True
                    reg.prefetch_gen += 1
                client_socks.extend(self._active_client_sockets.pop(tok, ()))
                client_socks.extend(self._pop_keepalive_sockets_locked(tok))
                up_resps.extend(self._active_upstream_resps.pop(tok, ()))
                tok_inflight = self._inflight_upstream_by_token.pop(tok, ())
                for s in tok_inflight:
                    self._inflight_upstream_sockets.discard(s)
                    inflight_socks.append(s)
                tok_remux = self._active_remux_by_token.pop(tok, ())
                for rmx in tok_remux:
                    self._remux_sessions.discard(rmx)
                    remux_list.append(rmx)
        for fut in prefetch_futs:
            self._cancel_future_quietly(fut)
        if cancel_stream:
            self._discard_token_caches(tree)
        self._abort_unique_sockets(client_socks + inflight_socks)
        for resp in up_resps:
            self._abort_upstream_response(resp)
        for rmx in remux_list:
            try:
                rmx.close()
            except (OSError, RuntimeError, ValueError):
                _log.debug("close remux session failed during abort_stream_sockets", exc_info=True)

    def cancel_all_streams(self) -> None:
        """Cancel all registered streams and abort every active loopback, keep-alive & upstream socket."""
        with self._lock:
            self._pinned_roots.clear()
            self._pin_counts.clear()
            self._pin_generations.clear()
            self._active_stream_root = ""
            self._burst_pending_by_root.clear()
            self._burst_deferred_by_root.clear()
            self._prefetch_inflight.clear()
            prefetch_futs: list[object] = [
                f for bucket in self._prefetch_futures_by_token.values() for f in bucket
            ]
            self._prefetch_futures_by_token.clear()
            self._prefetch_socks_by_token.clear()
            self._prefetch_resps_by_token.clear()
            for reg in self._streams.values():
                reg.cancelled = True
                reg.prefetch_gen += 1
            client_socks: list[object] = [s for bucket in self._active_client_sockets.values() for s in bucket]
            self._active_client_sockets.clear()
            for bucket in self._keepalive_client_sockets.values():
                client_socks.extend(bucket)
            self._keepalive_client_sockets.clear()
            self._sock_last_token.clear()
            client_socks.extend(self._all_client_sockets)
            self._all_client_sockets.clear()
            inflight_socks = list(self._inflight_upstream_sockets)
            self._inflight_upstream_sockets.clear()
            self._inflight_upstream_by_token.clear()
            up_resps = [r for bucket in self._active_upstream_resps.values() for r in bucket]
            self._active_upstream_resps.clear()
            remux_list = list(self._remux_sessions)
            self._remux_sessions.clear()
            self._active_remux_by_token.clear()
            self._mp4_header_meta.clear()
        self._meta_cache.clear()
        self._seg_cache.clear()
        for fut in prefetch_futs:
            self._cancel_future_quietly(fut)
        self._abort_unique_sockets(client_socks + inflight_socks)
        for resp in up_resps:
            self._abort_upstream_response(resp)
        for rmx in remux_list:
            try:
                rmx.close()
            except (OSError, RuntimeError, ValueError):
                _log.debug("close remux session failed during cancel_all_streams", exc_info=True)

    def start(self) -> int:
        with self._lock:
            if self._server is not None:
                return self.port
            self._stopping = False
            if (
                self._prefetch_pool is None
                or self._prefetch_pool_shutdown
                or getattr(self._prefetch_pool, "_shutdown", False)
            ):
                self._prefetch_pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="og-hls-prefetch")
            if (
                self._burst_pool is None
                or self._prefetch_pool_shutdown
                or getattr(self._burst_pool, "_shutdown", False)
            ):
                self._burst_pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="og-hls-burst")
            self._prefetch_pool_shutdown = False
            proxy_ref = self

            class _Handler(BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"
                disable_nagle_algorithm = True

                def log_message(self, format, *args):  # noqa: A002
                    return

                def handle(self) -> None:
                    sock = getattr(self, "connection", None)
                    if not proxy_ref._register_handler_socket(sock, server=self.server):
                        self.close_connection = True
                        return
                    try:
                        super().handle()
                    except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, OSError, ValueError):
                        self.close_connection = True
                    finally:
                        proxy_ref._unregister_handler_socket(sock)

                def finish(self) -> None:
                    try:
                        super().finish()
                    except (OSError, ValueError):
                        pass

                def handle_one_request(self) -> None:
                    if not proxy_ref._is_handler_server_active(self):
                        self.close_connection = True
                        return
                    try:
                        super().handle_one_request()
                    except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
                        self.close_connection = True
                    except (OSError, ValueError):
                        _log.debug("local proxy request socket error", exc_info=True)
                        self.close_connection = True
                    if not proxy_ref._is_handler_server_active(self):
                        self.close_connection = True

                def _is_loopback(self) -> bool:
                    return str(self.client_address[0]) in ("127.0.0.1", "::1")

                def do_HEAD(self) -> None:  # noqa: N802
                    self._handle(head_only=True)

                def do_GET(self) -> None:  # noqa: N802
                    self._handle(head_only=False)

                def _handle(self, *, head_only: bool) -> None:
                    if not proxy_ref._is_handler_server_active(self):
                        self.close_connection = True
                        return
                    if not self._is_loopback():
                        self.send_error(403, "Loopback only")
                        return
                    sp = urlsplit(self.path)
                    parts = [p for p in sp.path.split("/") if p]
                    if len(parts) < 2:
                        self.send_error(404)
                        return
                    route, token = parts[0], parts[1]
                    reg = proxy_ref._get_stream(token)
                    if reg is None:
                        self.send_error(404, "Unknown stream")
                        return
                    if (
                        reg.cancelled
                        or not proxy_ref._is_handler_server_active(self)
                        or not proxy_ref._register_client_socket(token, self.connection, server=self.server)
                    ):
                        self.close_connection = True
                        try:
                            self.send_error(410, "Stream cancelled")
                        except OSError:
                            pass
                        return
                    try:
                        if route == "stream":
                            qs = parse_qs(sp.query)
                            raw_ts = (qs.get("timeshift") or [""])[0].strip()
                            if raw_ts and not head_only and (reg.public_only or reg.is_live):
                                try:
                                    ts_sec = int(float(raw_ts))
                                except ValueError:
                                    ts_sec = 0
                                if 15 <= ts_sec <= 180:
                                    synth = proxy_ref._synthesize_timeshift_playlist(reg, ts_sec)
                                    if synth is not None:
                                        body = synth.encode("utf-8")
                                        keep_alive = (
                                            not reg.cancelled and proxy_ref._is_handler_server_active(self)
                                        )
                                        self.send_response(200)
                                        self.send_header("Content-Type", "application/vnd.apple.mpegurl; charset=utf-8")
                                        self.send_header("Content-Length", str(len(body)))
                                        self.send_header("Cache-Control", "no-store, no-cache")
                                        self.send_header("Connection", "keep-alive" if keep_alive else "close")
                                        if not keep_alive:
                                            self.close_connection = True
                                        self.end_headers()
                                        try:
                                            self.wfile.write(body)
                                        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                                            self.close_connection = True
                                        return
                            target_url = reg.url
                            req_fname = parts[2] if len(parts) >= 3 else ""
                        elif route == "seg":
                            qs = parse_qs(sp.query)
                            raw_u = (qs.get("u") or [""])[0]
                            sig = (qs.get("sig") or [""])[0]
                            if not raw_u or not proxy_ref._verify_sig(token, raw_u, sig):
                                self.send_error(403, "Invalid segment signature")
                                return
                            target_url = raw_u
                            req_fname = parts[2] if len(parts) >= 3 else ""
                        elif route == "remux":
                            proxy_ref._serve_remux(self, reg, head_only=head_only)
                            return
                        elif route == "audio":
                            proxy_ref._serve_audio(self, reg, head_only=head_only)
                            return
                        else:
                            self.send_error(404)
                            return

                        proxy_ref._proxy_request(self, reg, target_url, req_fname=req_fname, head_only=head_only)
                    finally:
                        if reg.cancelled or not proxy_ref._is_handler_server_active(self):
                            self.close_connection = True
                        proxy_ref._unregister_client_socket(token, self.connection)

            srv = _TrackedProxyHTTPServer(("127.0.0.1", 0), _Handler)
            self.port = int(srv.server_address[1])
            self._server = srv
            th = threading.Thread(
                target=srv.serve_forever,
                kwargs={"poll_interval": 0.01},
                name="og-cinema-proxy",
                daemon=True,
            )
            th.start()
            self._thread = th
            return self.port

    def _prune_draining_locked(self) -> None:
        for th in list(self._draining_threads):
            if not th.is_alive():
                self._draining_threads.discard(th)
        for srv in list(self._draining_servers):
            if not srv.active_worker_threads():
                self._draining_servers.discard(srv)
        for pool in list(self._draining_pools):
            threads = getattr(pool, "_threads", ())
            if not any(t.is_alive() for t in list(threads)):
                self._draining_pools.discard(pool)

    def _collect_owned_alive_threads(self) -> list[threading.Thread]:
        with self._lock:
            self._prune_draining_locked()
            candidates: list[threading.Thread] = []
            if self._thread is not None:
                candidates.append(self._thread)
            if self._server is not None:
                candidates.extend(self._server.active_worker_threads())
            if self._prefetch_pool is not None:
                candidates.extend(list(getattr(self._prefetch_pool, "_threads", ())))
            if self._burst_pool is not None:
                candidates.extend(list(getattr(self._burst_pool, "_threads", ())))
            candidates.extend(list(self._draining_threads))
            for srv in list(self._draining_servers):
                candidates.extend(srv.active_worker_threads())
            for pool in list(self._draining_pools):
                candidates.extend(list(getattr(pool, "_threads", ())))
        seen: set[int] = set()
        alive: list[threading.Thread] = []
        for th in candidates:
            tid = id(th)
            if tid in seen:
                continue
            seen.add(tid)
            if th.is_alive():
                alive.append(th)
        return alive

    def active_worker_count(self) -> int:
        """Return total alive threads owned by this proxy (server loop, HTTP workers, prefetch pool, reapers)."""
        return len(self._collect_owned_alive_threads())

    def _detach_state_for_teardown_locked(self):
        self._stopping = True
        srv = self._server
        self._server = None
        self.port = 0
        srv_thread = self._thread
        self._thread = None
        sessions = list(self._sessions.values())
        self._sessions.clear()
        pools = [p for p in (self._prefetch_pool, self._burst_pool) if p is not None]
        self._prefetch_pool_shutdown = True
        self._active_stream_root = ""
        self._burst_pending_by_root.clear()
        self._burst_deferred_by_root.clear()
        prefetch_futs: list[object] = [
            f for bucket in self._prefetch_futures_by_token.values() for f in bucket
        ]
        self._prefetch_futures_by_token.clear()
        self._prefetch_socks_by_token.clear()
        self._prefetch_resps_by_token.clear()
        for reg in self._streams.values():
            reg.cancelled = True
            reg.prefetch_gen += 1
        self._streams.clear()
        self._pinned_roots.clear()
        self._pin_counts.clear()
        self._pin_generations.clear()
        self._prefetch_inflight.clear()
        self._live_meta_keys.clear()
        client_socks: list[object] = [
            s for bucket in self._active_client_sockets.values() for s in bucket
        ]
        self._active_client_sockets.clear()
        for bucket in self._keepalive_client_sockets.values():
            client_socks.extend(bucket)
        self._keepalive_client_sockets.clear()
        self._sock_last_token.clear()
        client_socks.extend(self._all_client_sockets)
        self._all_client_sockets.clear()
        inflight_socks = list(self._inflight_upstream_sockets)
        self._inflight_upstream_sockets.clear()
        self._inflight_upstream_by_token.clear()
        up_resps = [r for bucket in self._active_upstream_resps.values() for r in bucket]
        self._active_upstream_resps.clear()
        remux_list = list(self._remux_sessions)
        self._remux_sessions.clear()
        self._active_remux_by_token.clear()
        self._meta_cache.clear()
        self._seg_cache.clear()
        self._mp4_header_meta.clear()
        self._prune_draining_locked()
        return srv, srv_thread, pools, prefetch_futs, sessions, client_socks, inflight_socks, up_resps, remux_list

    def stop(self) -> None:
        """Fast non-blocking teardown (<50ms): closes listening socket immediately and reaps resources."""
        with self._lock:
            (
                srv,
                srv_thread,
                pools,
                prefetch_futs,
                sessions,
                client_socks,
                inflight_socks,
                up_resps,
                remux_list,
            ) = self._detach_state_for_teardown_locked()
            if srv is not None:
                self._draining_servers.add(srv)
            if srv_thread is not None and srv_thread.is_alive():
                self._draining_threads.add(srv_thread)
            for p_obj in pools:
                self._draining_pools.add(p_obj)
        if srv is not None:
            srv.close_listening_socket_now()
        for fut in prefetch_futs:
            self._cancel_future_quietly(fut)
        self._abort_unique_sockets(client_socks + inflight_socks)
        for resp in up_resps:
            self._abort_upstream_response(resp)
        for p_obj in pools:
            try:
                p_obj.shutdown(wait=False, cancel_futures=True)
            except (RuntimeError, OSError):
                _log.debug("prefetch pool shutdown failed", exc_info=True)
        for rmx in remux_list:
            try:
                rmx.close()
            except (OSError, RuntimeError, ValueError):
                _log.debug("close remux/audio session failed during stop", exc_info=True)
        if srv is not None or sessions:
            def _reap(_srv=srv, _sessions=sessions) -> None:
                if _srv is not None:
                    try:
                        _srv.close_listening_socket_now()
                    except (OSError, RuntimeError):
                        _log.debug("local proxy server close failed", exc_info=True)
                for s in _sessions:
                    try:
                        s.close()
                    except (OSError, requests.RequestException, RuntimeError):
                        _log.debug("close pooled http session failed", exc_info=True)

            reaper = threading.Thread(
                target=_reap,
                name="og-cinema-proxy-reaper",
                daemon=True,
            )
            with self._lock:
                self._draining_threads.add(reaper)
            reaper.start()

    def shutdown(self, timeout: float = 5.0) -> bool:
        """Deterministic drain: immediately close listening sockets, abort in-flight I/O, and join all workers.

        Returns True when 0 proxy worker/server/prefetch threads remain alive within ``timeout`` seconds.
        """
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._lock:
            (
                srv,
                srv_thread,
                pools,
                prefetch_futs,
                sessions,
                client_socks,
                inflight_socks,
                up_resps,
                remux_list,
            ) = self._detach_state_for_teardown_locked()
            if srv is not None:
                self._draining_servers.add(srv)
            if srv_thread is not None and srv_thread.is_alive():
                self._draining_threads.add(srv_thread)
            for p_obj in pools:
                self._draining_pools.add(p_obj)
            servers_to_close = list(self._draining_servers)
            pools_to_close = list(self._draining_pools)

        # 1. Close listening sockets immediately so no new connections can be accepted
        for s_obj in servers_to_close:
            try:
                s_obj.close_listening_socket_now()
            except (OSError, RuntimeError):
                _log.debug("close listening socket failed during shutdown", exc_info=True)

        # 2. Cancel queued prefetch futures, abort active sockets/responses, and wake executor pools early
        for fut in prefetch_futs:
            self._cancel_future_quietly(fut)
        self._abort_unique_sockets(client_socks + inflight_socks)
        for resp in up_resps:
            self._abort_upstream_response(resp)

        # 3. Signal all prefetch & burst pool workers to exit in parallel with session/remux cleanup
        for p_obj in pools_to_close:
            try:
                p_obj.shutdown(wait=False, cancel_futures=True)
            except (RuntimeError, OSError):
                _log.debug("prefetch pool shutdown failed during shutdown", exc_info=True)

        for rmx in remux_list:
            try:
                rmx.close()
            except (OSError, RuntimeError, ValueError):
                _log.debug("close remux session failed during shutdown", exc_info=True)
        for s in sessions:
            try:
                s.close()
            except (OSError, requests.RequestException, RuntimeError):
                _log.debug("close pooled http session failed during shutdown", exc_info=True)

        # 4. Deterministically join all owned threads (server loop, HTTP workers, prefetch/burst pools, reapers)
        current = threading.current_thread()
        while True:
            alive = [t for t in self._collect_owned_alive_threads() if t is not current]
            if not alive:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                break
            per_thread = min(0.015, max(0.002, remaining / max(1, len(alive))))
            for th in alive:
                rem = deadline - time.monotonic()
                if rem <= 0.0:
                    break
                th.join(timeout=min(per_thread, rem))
            # Sweep any sockets/futures/remuxes that raced right before stopping flag settled
            with self._lock:
                extra_futs = [f for b in self._prefetch_futures_by_token.values() for f in b]
                self._prefetch_futures_by_token.clear()
                self._prefetch_socks_by_token.clear()
                self._prefetch_resps_by_token.clear()
                extra_socks: list[object] = (
                    list(self._all_client_sockets)
                    + list(self._inflight_upstream_sockets)
                    + [s for b in self._active_client_sockets.values() for s in b]
                    + [s for b in self._keepalive_client_sockets.values() for s in b]
                )
                self._all_client_sockets.clear()
                self._active_client_sockets.clear()
                self._keepalive_client_sockets.clear()
                self._sock_last_token.clear()
                self._inflight_upstream_sockets.clear()
                self._inflight_upstream_by_token.clear()
                extra_resps = [r for b in self._active_upstream_resps.values() for r in b]
                self._active_upstream_resps.clear()
                extra_remux = list(self._remux_sessions)
                self._remux_sessions.clear()
                self._active_remux_by_token.clear()
            for fut in extra_futs:
                self._cancel_future_quietly(fut)
            if extra_socks:
                self._abort_unique_sockets(extra_socks)
            for r in extra_resps:
                self._abort_upstream_response(r)
            for rmx in extra_remux:
                try:
                    rmx.close()
                except (OSError, RuntimeError, ValueError):
                    _log.debug("close raced remux session failed during shutdown", exc_info=True)

        with self._lock:
            self._prune_draining_locked()
        return self.active_worker_count() == 0

    def _abort_evicted_resources(
        self,
        socks: list[object],
        resps: list[object],
        remux_list: list[object],
    ) -> None:
        if socks:
            self._abort_unique_sockets(socks)
        for resp in resps:
            self._abort_upstream_response(resp)
        for rmx in remux_list:
            try:
                rmx.close()
            except (OSError, RuntimeError, ValueError):
                _log.debug("close evicted remux session failed", exc_info=True)

    def _evict_oldest_stream_locked(
        self,
        *,
        protect_root: str = "",
        max_streams: int = 64,
    ) -> tuple[list[object], list[object], list[object]]:
        # Prune stale pins whose streams no longer exist or are all cancelled
        for pinned_root in list(self._pinned_roots):
            has_live = any(
                (not reg.cancelled) and (k == pinned_root or reg.root_token == pinned_root)
                for k, reg in self._streams.items()
            )
            if not has_live:
                self._clear_pin_locked(pinned_root)

        protected = set(self._pinned_roots)
        if protect_root:
            protected.add(protect_root)

        evict_socks: list[object] = []
        evict_resps: list[object] = []
        evict_remux: list[object] = []
        hard_cap = max(max_streams * 2, 128)

        while len(self._streams) >= max_streams:
            evict_key = None
            best_rank: tuple[int, float, int] | None = None
            for k, reg in self._streams.items():
                r_root = reg.root_token or k
                if k == protect_root or r_root == protect_root:
                    continue
                if (not reg.cancelled) and (k in protected or r_root in protected):
                    continue
                rank = (0 if reg.cancelled else 1, reg.last_access_ts, reg.access_seq)
                if best_rank is None or rank < best_rank:
                    best_rank = rank
                    evict_key = k

            if evict_key is None:
                # Only break pin protection if total registered streams hit hard safety cap
                if len(self._streams) < hard_cap:
                    break
                best_pin_rank: tuple[int, float, int] | None = None
                for k, reg in self._streams.items():
                    r_root = reg.root_token or k
                    if k == protect_root or r_root == protect_root:
                        continue
                    pin_rank = (int(reg.pin_gen), reg.last_access_ts, reg.access_seq)
                    if best_pin_rank is None or pin_rank < best_pin_rank:
                        best_pin_rank = pin_rank
                        evict_key = k
                if evict_key is None:
                    break

            evicted = self._streams.pop(evict_key, None)
            if evicted is None:
                break
            evicted.cancelled = True
            evicted.prefetch_gen += 1
            ev_prefix = f"{evict_key}|"
            self._meta_cache.discard_prefix(ev_prefix)
            self._seg_cache.discard_prefix(ev_prefix)
            if self._mp4_header_meta:
                for mk in list(self._mp4_header_meta.keys()):
                    if mk.startswith(ev_prefix):
                        self._mp4_header_meta.pop(mk, None)
            ev_futs, ev_psocks, ev_presps = self._pop_prefetch_resources_locked(
                (evict_key,), bump_gen=False
            )
            for fut in ev_futs:
                self._cancel_future_quietly(fut)
            evict_socks.extend(ev_psocks)
            evict_resps.extend(ev_presps)
            if evicted.root_token:
                parent_reg = self._streams.get(evicted.root_token)
                if parent_reg is not None:
                    for u_k, c_tok in list(parent_reg._child_tokens.items()):
                        if c_tok == evict_key:
                            parent_reg._child_tokens.pop(u_k, None)
            else:
                evicted._child_tokens.clear()
            ev_root = evicted.root_token or evict_key
            if not any((not r.cancelled) and (tk == ev_root or r.root_token == ev_root) for tk, r in self._streams.items()):
                self._clear_pin_locked(ev_root)
                protected.discard(ev_root)

            evict_socks.extend(self._active_client_sockets.pop(evict_key, ()))
            evict_socks.extend(self._pop_keepalive_sockets_locked(evict_key))
            evict_resps.extend(self._active_upstream_resps.pop(evict_key, ()))
            tok_inflight = self._inflight_upstream_by_token.pop(evict_key, ())
            for s in tok_inflight:
                self._inflight_upstream_sockets.discard(s)
                evict_socks.append(s)
            tok_remux = self._active_remux_by_token.pop(evict_key, ())
            for rmx in tok_remux:
                self._remux_sessions.discard(rmx)
                evict_remux.append(rmx)

        return evict_socks, evict_resps, evict_remux

    def _register_child_stream(self, parent_reg: _RegisteredStream, child_url: str) -> _RegisteredStream:
        root = parent_reg.root_token or parent_reg.token
        clean_url = str(child_url or "").strip()
        evict_socks: list[object] = []
        evict_resps: list[object] = []
        evict_remux: list[object] = []
        with self._lock:
            root_reg = self._streams.get(root) or parent_reg
            existing_tok = root_reg._child_tokens.get(clean_url)
            if existing_tok:
                existing = self._streams.get(existing_tok)
                if existing is not None:
                    self._access_seq += 1
                    existing.last_access_ts = time.monotonic()
                    existing.access_seq = self._access_seq
                    return existing
            child_token = secrets.token_urlsafe(18)
            child_headers = _strip_cross_origin_auth_headers(parent_reg.headers, parent_reg.url, clean_url)
            self._access_seq += 1
            child_reg = _RegisteredStream(
                token=child_token,
                url=clean_url,
                headers=child_headers,
                proxy=parent_reg.proxy,
                filter_ads=parent_reg.filter_ads,
                ad_strip=parent_reg.ad_strip,
                public_only=parent_reg.public_only,
                trusted_proxy=parent_reg.trusted_proxy,
                is_live=parent_reg.is_live or root_reg.is_live,
                timeshift_ring=root_reg.timeshift_ring,
                _timeshift_ram_box=root_reg._timeshift_ram_box,
                cancelled=bool(parent_reg.cancelled or root_reg.cancelled),
                root_token=root,
                access_seq=self._access_seq,
                pin_gen=self._pin_generations.get(root, 0),
                is_prewarm=bool(parent_reg.is_prewarm or root_reg.is_prewarm),
                was_prewarmed=bool(parent_reg.was_prewarmed or root_reg.was_prewarmed),
            )
            evict_socks, evict_resps, evict_remux = self._evict_oldest_stream_locked(protect_root=root)
            self._streams[child_token] = child_reg
            root_reg._child_tokens[clean_url] = child_token
        self._abort_evicted_resources(evict_socks, evict_resps, evict_remux)
        return child_reg

    def register_stream(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        proxy: str | None = None,
        filter_ads: bool = True,
        ad_strip: bool | None = None,
        clear_seg_cache: bool = True,
        public_only: bool = False,
        trusted_proxy: str | None = None,
        root_token: str = "",
    ) -> str:
        if public_only:
            if proxy:
                raise ValueError("public_only streams do not support proxy URLs")
            _validate_public_url_syntactic(url)
        trusted = _validate_trusted_proxy(trusted_proxy)
        if not self.running:
            self.start()
        token = secrets.token_urlsafe(18)
        clean_hdrs = {str(k): str(v) for k, v in (headers or {}).items() if str(k).strip() and str(v).strip()}
        eff_ad_strip = (bool(ad_strip) if ad_strip is not None else bool(filter_ads)) and not bool(public_only)
        reg = _RegisteredStream(
            token=token,
            url=str(url or "").strip(),
            headers=clean_hdrs,
            proxy=proxy or None,
            filter_ads=bool(filter_ads) if ad_strip is None else bool(ad_strip),
            ad_strip=eff_ad_strip,
            public_only=bool(public_only),
            trusted_proxy=trusted,
            root_token=str(root_token or ""),
        )
        superseded_futs: list[object] = []
        superseded_socks: list[object] = []
        superseded_resps: list[object] = []
        with self._lock:
            self._access_seq += 1
            reg.access_seq = self._access_seq
            eff_root = reg.root_token or token
            reg.pin_gen = self._pin_generations.get(eff_root, 0)
            evict_socks, evict_resps, evict_remux = self._evict_oldest_stream_locked(protect_root=eff_root)
            self._streams[token] = reg
            if clear_seg_cache:
                self._active_stream_root = eff_root
                superseded_tokens: set[str] = set()
                candidate_tokens = (
                    set(self._streams.keys())
                    | set(self._prefetch_futures_by_token.keys())
                    | set(self._prefetch_socks_by_token.keys())
                    | set(self._prefetch_resps_by_token.keys())
                    | set(self._burst_pending_by_root.keys())
                    | set(self._burst_deferred_by_root.keys())
                )
                for tok in candidate_tokens:
                    s_reg = self._streams.get(tok)
                    s_root = (s_reg.root_token or tok) if s_reg is not None else tok
                    if tok == token or s_root == eff_root:
                        continue
                    superseded_tokens.add(tok)
                superseded_futs, superseded_socks, superseded_resps = self._pop_prefetch_resources_locked(
                    superseded_tokens, bump_gen=True
                )
                self._prefetch_inflight.clear()
        self._abort_evicted_resources(evict_socks, evict_resps, evict_remux)
        if clear_seg_cache:
            self._abort_prefetch_resources(superseded_futs, superseded_socks, superseded_resps)
            self._seg_cache.clear()
            with self._lock:
                self._mp4_header_meta.clear()
            self._close_all_remux()
        fname = _proxy_filename(reg.url, is_hls_segment=False)
        if fname in ("chunk.ts", "stream.bin") and ".mp4" in reg.url.lower():
            fname = "video.mp4"
        return f"http://127.0.0.1:{self.port}/stream/{token}/{fname}"

    def _cancel_sub_stream(self, u: str) -> None:
        sub_tok = self._extract_token(u)
        if not sub_tok:
            return
        with self._lock:
            sub_reg = self._streams.pop(sub_tok, None)
            if sub_reg is not None:
                sub_reg.cancelled = True
                sub_reg.prefetch_gen += 1
            sub_client = list(self._active_client_sockets.pop(sub_tok, ()))
            sub_client.extend(self._pop_keepalive_sockets_locked(sub_tok))
            sub_resps = list(self._active_upstream_resps.pop(sub_tok, ()))
            sub_inflight = list(self._inflight_upstream_by_token.pop(sub_tok, ()))
            for s in sub_inflight:
                self._inflight_upstream_sockets.discard(s)
        self._abort_unique_sockets(sub_client + sub_inflight)
        for r in sub_resps:
            self._abort_upstream_response(r)

    def _close_all_audio(self) -> None:
        with self._lock:
            audio_tokens: set[str] = {tok for tok, reg in self._streams.items() if reg.is_audio}
            tree_tokens: set[str] = set()
            for tok in audio_tokens:
                tree_tokens.update(self._resolve_tree_tokens_locked(tok))
            audio_remux: list[object] = []
            client_socks: list[object] = []
            inflight_socks: list[object] = []
            up_resps: list[object] = []
            audio_futs, audio_psocks, audio_presps = self._pop_prefetch_resources_locked(
                tree_tokens, bump_gen=False
            )
            inflight_socks.extend(audio_psocks)
            up_resps.extend(audio_presps)
            for tok in tree_tokens:
                self._clear_pin_locked(tok)
                reg = self._streams.get(tok)
                if reg is not None:
                    reg.cancelled = True
                    reg.prefetch_gen += 1
                tok_remux = self._active_remux_by_token.pop(tok, ())
                for rmx in tok_remux:
                    self._remux_sessions.discard(rmx)
                    audio_remux.append(rmx)
                client_socks.extend(self._active_client_sockets.pop(tok, ()))
                client_socks.extend(self._pop_keepalive_sockets_locked(tok))
                up_resps.extend(self._active_upstream_resps.pop(tok, ()))
                tok_inflight = self._inflight_upstream_by_token.pop(tok, ())
                for s in tok_inflight:
                    self._inflight_upstream_sockets.discard(s)
                    inflight_socks.append(s)
        for fut in audio_futs:
            self._cancel_future_quietly(fut)
        self._abort_unique_sockets(client_socks + inflight_socks)
        for resp in up_resps:
            self._abort_upstream_response(resp)
        for rmx in audio_remux:
            try:
                rmx.close()
            except (OSError, RuntimeError, ValueError):
                _log.debug("close audio transcode session failed", exc_info=True)

    def register_audio_stream(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        force_ffmpeg_wav: bool = False,
        proxy: str | None = None,
        ext: str = "",
    ) -> str:
        """Register a Hi-Res lossless audio stream at /audio/<id>/track.<ext> (with optional 24-bit WAV FFmpeg pipe)."""
        if not self.running:
            self.start()
        self._close_all_audio()
        token = secrets.token_urlsafe(18)
        clean_hdrs = {str(k): str(v) for k, v in (headers or {}).items() if str(k).strip() and str(v).strip()}
        src = str(url or "").strip()
        hint_ext = str(ext or "").strip().lstrip(".").lower()
        if not (hint_ext.isalnum() and 1 <= len(hint_ext) <= 6):
            hint_ext = ""
        if force_ffmpeg_wav:
            resolved_ext = "wav"
        elif hint_ext:
            resolved_ext = hint_ext
        else:
            raw_ext = Path(urlsplit(src).path).suffix.lstrip(".").lower()
            resolved_ext = raw_ext if (raw_ext.isalnum() and 1 <= len(raw_ext) <= 6) else "flac"
        reg = _RegisteredStream(
            token=token,
            url=src,
            headers=clean_hdrs,
            proxy=proxy or None,
            filter_ads=False,
            ad_strip=False,
            public_only=False,
            is_audio=True,
            force_ffmpeg_wav=bool(force_ffmpeg_wav),
            audio_ext=resolved_ext,
        )
        with self._lock:
            self._access_seq += 1
            reg.access_seq = self._access_seq
            evict_socks, evict_resps, evict_remux = self._evict_oldest_stream_locked(protect_root=token)
            self._streams[token] = reg
        self._abort_evicted_resources(evict_socks, evict_resps, evict_remux)
        return f"http://127.0.0.1:{self.port}/audio/{token}/track.{resolved_ext}"

    def _serve_audio(self, handler: BaseHTTPRequestHandler, reg: _RegisteredStream, *, head_only: bool) -> None:
        if reg.force_ffmpeg_wav:
            if head_only:
                handler.send_response(200)
                handler.send_header("Content-Type", "audio/wav")
                handler.send_header("Cache-Control", "no-store")
                handler.send_header("Connection", "close")
                handler.end_headers()
                return
            if reg.cancelled:
                handler.close_connection = True
                return
            sub_stream_url = ""
            try:
                scheme = (urlsplit(reg.url).scheme or "").lower()
                if scheme in ("http", "https"):
                    # Route FFmpeg input through a child loopback /stream/ endpoint on this proxy so
                    # socks5:// transport, SSRF redirect pinning, and cross-origin Cookie/Authorization
                    # stripping all apply automatically without exposing raw credentials to FFmpeg.
                    sub_stream_url = self.register_stream(
                        reg.url,
                        headers=reg.headers,
                        proxy=reg.proxy,
                        filter_ads=False,
                        ad_strip=False,
                        clear_seg_cache=False,
                        public_only=reg.public_only,
                        trusted_proxy=reg.trusted_proxy,
                        root_token=reg.root_token or reg.token,
                    )
                    ffmpeg_src = sub_stream_url
                else:
                    ffmpeg_src = reg.url
                session = _AudioWavTranscodeSession(
                    ffmpeg_src,
                    headers=None,
                    http_proxy=None,
                )
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                if sub_stream_url:
                    self._cancel_sub_stream(sub_stream_url)
                _log.debug("audio wav transcode start failed", exc_info=True)
                try:
                    handler.send_error(502, f"Audio WAV transcode unavailable: {exc}")
                except OSError:
                    handler.close_connection = True
                return
            if not self._register_remux_session(reg.token, session):
                session.close()
                if sub_stream_url:
                    self._cancel_sub_stream(sub_stream_url)
                handler.close_connection = True
                return
            try:
                handler.send_response(200)
                handler.send_header("Content-Type", "audio/wav")
                handler.send_header("Cache-Control", "no-store")
                handler.send_header("Connection", "close")
                handler.close_connection = True
                handler.end_headers()
                for chunk in session.iter_chunks(32768):
                    if reg.cancelled:
                        break
                    try:
                        handler.wfile.write(chunk)
                        self._record_bytes(len(chunk), reg)
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                        break
                    except OSError:
                        _log.debug("audio wav client write error", exc_info=True)
                        break
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                handler.close_connection = True
            except OSError:
                _log.debug("audio wav stream interrupted", exc_info=True)
                handler.close_connection = True
            finally:
                self._flush_recorded_bytes(reg)
                session.close()
                self._unregister_remux_session(reg.token, session)
                if sub_stream_url:
                    self._cancel_sub_stream(sub_stream_url)
            return

        if reg.cancelled:
            handler.close_connection = True
            return
        req_hdrs = {"User-Agent": _DEFAULT_UA, **reg.headers}
        rng = handler.headers.get("Range")
        if rng:
            req_hdrs["Range"] = rng
        sess = self._get_http_session(reg.proxy, public_only=False)
        method = "HEAD" if head_only else "GET"
        try:
            with self._upstream_request_ctx(reg.token):
                resp = sess.request(
                    method,
                    reg.url,
                    headers=req_hdrs,
                    stream=True,
                    timeout=(8.0, 25.0),
                    allow_redirects=True,
                )
        except (OSError, ValueError, requests.RequestException) as exc:
            if reg.cancelled:
                handler.close_connection = True
                return
            _log.debug("audio upstream fetch failed: %s", reg.url, exc_info=True)
            try:
                handler.send_error(502, f"Audio upstream fetch failed: {exc}")
            except OSError:
                handler.close_connection = True
            return
        if not self._register_upstream_resp(reg.token, resp):
            try:
                resp.close()
            except (OSError, ValueError, requests.RequestException):
                pass
            handler.close_connection = True
            return
        try:
            synthesized_head_cl: int | None = None
            status_to_send = resp.status_code
            if head_only and resp.status_code in (400, 403, 405, 501) and not reg.cancelled:
                probe_hdrs = {**req_hdrs, "Range": "bytes=0-0"}
                try:
                    with self._upstream_request_ctx(reg.token):
                        probe_resp = sess.request(
                            "GET",
                            reg.url,
                            headers=probe_hdrs,
                            stream=True,
                            timeout=(8.0, 25.0),
                            allow_redirects=True,
                        )
                except (OSError, ValueError, requests.RequestException):
                    probe_resp = None
                if probe_resp is not None:
                    self._unregister_upstream_resp(reg.token, resp)
                    try:
                        resp.close()
                    except (OSError, ValueError, requests.RequestException):
                        pass
                    resp = probe_resp
                    if not self._register_upstream_resp(reg.token, resp):
                        handler.close_connection = True
                        return
                    if resp.status_code in (200, 206):
                        status_to_send = 200
                        cr = (resp.headers.get("Content-Range") or "").strip()
                        m_tot = re.search(r"/(\d+)\s*$", cr)
                        if m_tot:
                            synthesized_head_cl = max(0, int(m_tot.group(1)))
                        elif resp.status_code == 200 and resp.headers.get("Content-Length"):
                            try:
                                synthesized_head_cl = max(0, int(resp.headers["Content-Length"]))
                            except ValueError:
                                synthesized_head_cl = None
            ext = reg.audio_ext or Path(urlsplit(reg.url).path).suffix.lstrip(".").lower()
            up_ctype = (resp.headers.get("Content-Type") or "").strip()
            if not up_ctype or up_ctype.lower() == "application/octet-stream":
                up_ctype = _AUDIO_MIME_BY_EXT.get(ext, up_ctype or "application/octet-stream")
            handler.send_response(status_to_send)
            handler.send_header("Content-Type", up_ctype)
            raw_cl = str(synthesized_head_cl) if synthesized_head_cl is not None else resp.headers.get("Content-Length")
            has_known_cl = False
            expected_cl = -1
            if raw_cl is not None:
                try:
                    cl_val = max(0, int(raw_cl))
                    handler.send_header("Content-Length", str(cl_val))
                    has_known_cl = True
                    expected_cl = cl_val
                except ValueError:
                    pass
            content_range = None if (head_only and status_to_send == 200 and synthesized_head_cl is not None) else resp.headers.get("Content-Range")
            if content_range is not None:
                handler.send_header("Content-Range", content_range)
            accept_ranges = resp.headers.get("Accept-Ranges") or "bytes"
            handler.send_header("Accept-Ranges", accept_ranges)
            handler.send_header("Cache-Control", "no-store")
            keep_alive = has_known_cl and not head_only and not reg.cancelled and self._is_handler_server_active(handler)
            handler.send_header("Connection", "keep-alive" if keep_alive else "close")
            if not keep_alive:
                handler.close_connection = True
            handler.end_headers()
            if head_only:
                if resp.status_code == 206 and not reg.cancelled:
                    self._drain_small_206_and_release(resp)
                return
            written = 0
            for chunk in resp.iter_content(chunk_size=65536):
                if reg.cancelled:
                    handler.close_connection = True
                    return
                if not chunk:
                    continue
                try:
                    handler.wfile.write(chunk)
                    written += len(chunk)
                    self._record_bytes(len(chunk), reg)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    handler.close_connection = True
                    return
                except OSError:
                    _log.debug("audio client write error", exc_info=True)
                    handler.close_connection = True
                    return
            self._flush_recorded_bytes(reg)
            if has_known_cl and written != expected_cl:
                handler.close_connection = True
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            handler.close_connection = True
        except (OSError, ValueError, requests.RequestException):
            _log.debug("audio upstream stream interrupted: %s", reg.url, exc_info=True)
            handler.close_connection = True
        finally:
            self._flush_recorded_bytes(reg)
            self._unregister_upstream_resp(reg.token, resp)
            try:
                resp.close()
            except (OSError, ValueError, requests.RequestException):
                _log.debug("close audio upstream response failed", exc_info=True)

    def _close_all_remux(self) -> None:
        with self._lock:
            remux_list = list(self._remux_sessions)
            self._remux_sessions.clear()
            remux_tokens: set[str] = set(self._active_remux_by_token.keys())
            self._active_remux_by_token.clear()
            for tok, reg in self._streams.items():
                if reg.is_remux:
                    remux_tokens.add(tok)
            tree_tokens: set[str] = set()
            for tok in remux_tokens:
                tree_tokens.update(self._resolve_tree_tokens_locked(tok))
            client_socks: list[object] = []
            inflight_socks: list[object] = []
            up_resps: list[object] = []
            remux_futs, remux_psocks, remux_presps = self._pop_prefetch_resources_locked(
                tree_tokens, bump_gen=False
            )
            inflight_socks.extend(remux_psocks)
            up_resps.extend(remux_presps)
            for tok in tree_tokens:
                self._clear_pin_locked(tok)
                reg = self._streams.get(tok)
                if reg is not None:
                    reg.cancelled = True
                    reg.prefetch_gen += 1
                client_socks.extend(self._active_client_sockets.pop(tok, ()))
                client_socks.extend(self._pop_keepalive_sockets_locked(tok))
                up_resps.extend(self._active_upstream_resps.pop(tok, ()))
                tok_inflight = self._inflight_upstream_by_token.pop(tok, ())
                for s in tok_inflight:
                    self._inflight_upstream_sockets.discard(s)
                    inflight_socks.append(s)
        for fut in remux_futs:
            self._cancel_future_quietly(fut)
        self._abort_unique_sockets(client_socks + inflight_socks)
        for resp in up_resps:
            self._abort_upstream_response(resp)
        for rmx in remux_list:
            try:
                rmx.close()
            except (OSError, RuntimeError, ValueError):
                _log.debug("close remux session failed", exc_info=True)

    def register_remux_stream(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        public_only: bool = True,
        trusted_proxy: str | None = None,
        start_sec: float = 0.0,
        audio_offset_ms: int = 0,
    ) -> str:
        """Register a stream to be transparently remuxed via bundled FFmpeg MPEG-TS pipe.

        When ``audio_offset_ms != 0``, spawns a zero-transcode ``-itsoffset`` stream-copy pipeline
        (``-c copy``) that shifts audio PTS relative to video without re-encoding.
        """
        if public_only:
            _validate_public_url_syntactic(url)
        trusted = _validate_trusted_proxy(trusted_proxy)
        if not self.running:
            self.start()
        self._close_all_remux()
        token = secrets.token_urlsafe(18)
        clean_hdrs = {str(k): str(v) for k, v in (headers or {}).items() if str(k).strip() and str(v).strip()}
        try:
            raw_ss = float(start_sec or 0.0)
            ss = max(0.0, raw_ss) if math.isfinite(raw_ss) else 0.0
        except (TypeError, ValueError, OverflowError):
            ss = 0.0
        try:
            raw_off = float(audio_offset_ms or 0)
            a_offset_ms = int(round(raw_off)) if math.isfinite(raw_off) else 0
        except (TypeError, ValueError, OverflowError):
            a_offset_ms = 0
        a_offset_ms = max(-_MAX_AUDIO_OFFSET_MS, min(_MAX_AUDIO_OFFSET_MS, a_offset_ms))
        reg = _RegisteredStream(
            token=token,
            url=str(url or "").strip(),
            headers=clean_hdrs,
            proxy=None,
            filter_ads=False,
            public_only=bool(public_only),
            trusted_proxy=trusted,
            is_remux=True,
            start_sec=ss,
            audio_offset_ms=a_offset_ms,
        )
        with self._lock:
            self._access_seq += 1
            reg.access_seq = self._access_seq
            evict_socks, evict_resps, evict_remux = self._evict_oldest_stream_locked(protect_root=token)
            self._streams[token] = reg
        self._abort_evicted_resources(evict_socks, evict_resps, evict_remux)
        return f"http://127.0.0.1:{self.port}/remux/{token}/live.ts"

    def _serve_remux(self, handler: BaseHTTPRequestHandler, reg: _RegisteredStream, *, head_only: bool) -> None:
        if head_only:
            handler.send_response(200)
            handler.send_header("Content-Type", "video/mp2t")
            handler.send_header("Cache-Control", "no-store")
            handler.send_header("Connection", "close")
            handler.end_headers()
            return
        from .live_ffmpeg_bridge import LiveFFmpegRemuxSession

        def _cancel_sub_only(u: str) -> None:
            sub_tok = self._extract_token(u)
            if not sub_tok:
                return
            with self._lock:
                sub_reg = self._streams.pop(sub_tok, None)
                if sub_reg is not None:
                    sub_reg.cancelled = True
                    sub_reg.prefetch_gen += 1
                sub_client = list(self._active_client_sockets.pop(sub_tok, ()))
                sub_client.extend(self._pop_keepalive_sockets_locked(sub_tok))
                sub_resps = list(self._active_upstream_resps.pop(sub_tok, ()))
                sub_inflight = list(self._inflight_upstream_by_token.pop(sub_tok, ()))
                for s in sub_inflight:
                    self._inflight_upstream_sockets.discard(s)
            self._abort_unique_sockets(sub_client + sub_inflight)
            for r in sub_resps:
                self._abort_upstream_response(r)

        sub_stream_url = ""
        try:
            if reg.public_only:
                live_catalog.validate_public_http_url(reg.url)
            # Route FFmpeg input through a child loopback /stream/ endpoint on this proxy so every
            # redirect hop, HLS child playlist, segment, and SOCKS5 trusted_proxy obeys our SSRF/DNS policy.
            sub_stream_url = self.register_stream(
                reg.url,
                headers=reg.headers,
                proxy=None,
                filter_ads=False,
                ad_strip=False,
                clear_seg_cache=False,
                public_only=reg.public_only,
                trusted_proxy=reg.trusted_proxy,
                root_token=reg.root_token or reg.token,
            )
            remux_kwargs: dict[str, object] = {
                "headers": None,
                "public_only": False,
                "http_proxy": None,
                "start_sec": reg.start_sec,
            }
            if reg.audio_offset_ms != 0:
                remux_kwargs["audio_offset_ms"] = reg.audio_offset_ms
            session = LiveFFmpegRemuxSession(sub_stream_url, **remux_kwargs)
        except live_catalog.PublicHTTPURLError:
            if sub_stream_url:
                _cancel_sub_only(sub_stream_url)
            try:
                handler.send_error(403, "Public stream URL rejected")
            except OSError:
                handler.close_connection = True
            return
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            if sub_stream_url:
                _cancel_sub_only(sub_stream_url)
            _log.debug("remux session start failed", exc_info=True)
            try:
                handler.send_error(502, f"Remux unavailable: {exc}")
            except OSError:
                handler.close_connection = True
            return
        if not self._register_remux_session(reg.token, session):
            session.close()
            if sub_stream_url:
                _cancel_sub_only(sub_stream_url)
            handler.close_connection = True
            return
        try:
            handler.send_response(200)
            handler.send_header("Content-Type", "video/mp2t")
            handler.send_header("Cache-Control", "no-store")
            handler.send_header("Connection", "close")
            handler.close_connection = True
            handler.end_headers()
            for chunk in session.iter_chunks(32768):
                if reg.cancelled:
                    break
                try:
                    handler.wfile.write(chunk)
                    self._record_bytes(len(chunk), reg)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    break
                except OSError:
                    _log.debug("remux client write error", exc_info=True)
                    break
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            handler.close_connection = True
        except OSError:
            _log.debug("remux stream interrupted", exc_info=True)
            handler.close_connection = True
        finally:
            self._flush_recorded_bytes(reg)
            session.close()
            self._unregister_remux_session(reg.token, session)
            if sub_stream_url:
                _cancel_sub_only(sub_stream_url)

    def _cache_mp4_header_from_response(
        self,
        r_obj: _RegisteredStream,
        resp: requests.Response,
        cur_gen: int,
        *,
        cache_url: str,
    ) -> None:
        """Read at most 512 KB (ftyp+moov header) from *resp* into proxy cache with 600s prewarm protection."""
        norm_ctype = _normalize_content_type(resp.headers.get("Content-Type") or "")
        ctype_low = norm_ctype.lower()
        if "text/html" in ctype_low or "application/xhtml" in ctype_low:
            return
        total_size: int | None = None
        accept_ranges = False
        if resp.status_code == 206:
            cr = (resp.headers.get("Content-Range") or "").strip()
            m_cr = re.match(r"^\s*bytes\s+(\d+)-(\d+)/(\d+|\*)\s*$", cr, re.I)
            if not m_cr or int(m_cr.group(1)) != 0:
                return
            if m_cr.group(3) != "*":
                try:
                    total_size = int(m_cr.group(3))
                except ValueError:
                    total_size = None
            accept_ranges = True
        elif resp.status_code == 200:
            raw_cl = resp.headers.get("Content-Length")
            if raw_cl is not None:
                try:
                    total_size = max(0, int(raw_cl))
                except ValueError:
                    total_size = None
            accept_ranges = "bytes" in (resp.headers.get("Accept-Ranges") or "").lower()
        else:
            return

        buf = bytearray()
        truncated_large_200 = False
        for ch in resp.iter_content(chunk_size=32768):
            if r_obj.cancelled or r_obj.prefetch_gen != cur_gen:
                return
            if ch:
                remaining = _MP4_PREWARM_HEADER_BYTES - len(buf)
                if remaining <= 0:
                    truncated_large_200 = resp.status_code == 200
                    break
                if len(ch) >= remaining:
                    buf.extend(ch[:remaining])
                    if resp.status_code == 200 and (total_size is None or total_size > _MP4_PREWARM_HEADER_BYTES):
                        truncated_large_200 = True
                    break
                buf.extend(ch)
        if truncated_large_200:
            # Close unread tail socket cleanly so requests never attempts to drain a multi-GB body on reuse.
            self._abort_upstream_response(resp)
        elif resp.status_code == 206 and not r_obj.cancelled and r_obj.prefetch_gen == cur_gen:
            self._drain_small_206_and_release(resp)
        if not buf or r_obj.cancelled or r_obj.prefetch_gen != cur_gen:
            return
        head = bytes(buf)
        if head.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"#EXTM3U"):
            return
        is_complete = total_size is not None and len(head) >= total_size and total_size <= _MP4_PREWARM_HEADER_BYTES
        if is_complete and len(head) > total_size:
            head = head[:total_size]
        ckey = f"{r_obj.token}|{cache_url}"
        out_ctype = norm_ctype or "video/mp4"
        self._seg_cache.put(ckey, head, out_ctype, pinned=bool(r_obj.is_prewarm))
        with self._lock:
            self._mp4_header_meta[ckey] = (total_size, accept_ranges, is_complete)
            while len(self._mp4_header_meta) > 64:
                self._mp4_header_meta.pop(next(iter(self._mp4_header_meta)))

    def _prefetch_aes128_keys(
        self,
        r_obj: _RegisteredStream,
        sess: requests.Session,
        key_urls: list[str],
        cur_gen: int,
    ) -> None:
        """Prefetch AES-128 `.key` bytes for a VOD HLS stream with full SSRF public-IP validation (600s TTL)."""
        if not key_urls or r_obj.is_live or r_obj.cancelled:
            return
        for key_u in key_urls[:_MAX_PREWARM_AES_KEYS]:
            if r_obj.cancelled or r_obj.prefetch_gen != cur_gen:
                return
            scheme = (urlsplit(key_u).scheme or "").lower()
            if scheme not in ("http", "https"):
                continue
            ckey = f"{r_obj.token}|{key_u}"
            if self._meta_cache.get(ckey, ttl=_PREWARM_CACHE_TTL) is not None:
                continue
            if r_obj.public_only:
                try:
                    _validate_public_url_full(key_u)
                except live_catalog.PublicHTTPURLError:
                    _log.debug("prewarm AES-128 key rejected by SSRF policy: %s", key_u)
                    continue
            k_hdrs = _strip_cross_origin_auth_headers(
                {"User-Agent": _DEFAULT_UA, **r_obj.headers},
                r_obj.url,
                key_u,
            )
            k_resp = None
            try:
                with self._upstream_request_ctx(r_obj.token, is_prefetch=True, prefetch_gen=cur_gen):
                    k_resp = sess.get(
                        key_u,
                        headers=k_hdrs,
                        timeout=(6.0, 10.0),
                        stream=True,
                        allow_redirects=True,
                    )
                if not self._register_upstream_resp(
                    r_obj.token, k_resp, is_prefetch=True, prefetch_gen=cur_gen
                ):
                    try:
                        k_resp.close()
                    except (OSError, ValueError, requests.RequestException):
                        pass
                    return
                if k_resp.status_code == 200:
                    k_buf = bytearray()
                    for ch in k_resp.iter_content(chunk_size=4096):
                        if r_obj.cancelled or r_obj.prefetch_gen != cur_gen:
                            return
                        if ch:
                            k_buf.extend(ch)
                            if len(k_buf) >= 4096:
                                break
                    key_bytes = bytes(k_buf[:4096])
                    cc_low = (k_resp.headers.get("Cache-Control") or "").lower()
                    key_no_cache = (
                        r_obj.is_live
                        or "no-store" in cc_low
                        or "no-cache" in cc_low
                        or "max-age=0" in cc_low
                    )
                    if (
                        len(key_bytes) == 16
                        and not key_no_cache
                        and not r_obj.cancelled
                        and r_obj.prefetch_gen == cur_gen
                    ):
                        self._meta_cache.put(
                            ckey,
                            key_bytes,
                            "application/octet-stream",
                            pinned=bool(r_obj.is_prewarm),
                        )
            except live_catalog.PublicHTTPURLError:
                _log.debug("prewarm AES-128 key redirect rejected by SSRF policy: %s", key_u)
            except (OSError, ValueError, requests.RequestException):
                _log.debug("prewarm AES-128 key fetch failed: %s", key_u, exc_info=True)
            finally:
                if k_resp is not None:
                    self._unregister_upstream_resp(r_obj.token, k_resp)
                    try:
                        k_resp.close()
                    except (OSError, ValueError, requests.RequestException):
                        _log.debug("close prewarm key response failed", exc_info=True)

    def prewarm_next_stream(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        proxy: str | None = None,
        filter_ads: bool = True,
        ad_strip: bool | None = None,
        public_only: bool = False,
        trusted_proxy: str | None = None,
    ) -> str:
        """Register & asynchronously prewarm an upcoming episode for seamless autoplay (600s TTL).

        - HLS VOD streams: caches rewritten M3U8 manifest, AES-128 `.key` bytes (with full SSRF
          validation), fMP4 init map, and initial TS head segments.
        - Direct `.mp4` streams: issues a `Range: bytes=0-524287` (512 KB `ftyp+moov` header)
          prefetch into proxy cache so switching starts in <250ms.
        """
        proxy_url = self.register_stream(
            url,
            headers=headers,
            proxy=proxy,
            filter_ads=filter_ads,
            ad_strip=ad_strip,
            clear_seg_cache=False,
            public_only=public_only,
            trusted_proxy=trusted_proxy,
        )
        parts = [p for p in urlsplit(proxy_url).path.split("/") if p]
        token = parts[1] if len(parts) >= 2 else ""
        reg = self._get_stream(token)
        if reg is None or not self.running:
            return proxy_url
        with self._lock:
            reg.is_prewarm = True
            reg.was_prewarmed = True
            start_gen = reg.prefetch_gen

        def _prewarm_job(r_obj: _RegisteredStream = reg, init_gen: int = start_gen) -> None:
            cur_gen = init_gen
            try:
                if r_obj.cancelled or r_obj.prefetch_gen != cur_gen:
                    return
                sess = self._get_http_session(
                    r_obj.proxy, public_only=r_obj.public_only, trusted_proxy=r_obj.trusted_proxy
                )
                cur_u = r_obj.url
                for hop_idx in range(2):
                    if r_obj.cancelled or r_obj.prefetch_gen != cur_gen:
                        return
                    if r_obj.public_only:
                        _validate_public_url_full(cur_u)
                    hdrs = _strip_cross_origin_auth_headers(
                        {"User-Agent": _DEFAULT_UA, **r_obj.headers},
                        r_obj.url,
                        cur_u,
                    )
                    is_mp4_target = hop_idx == 0 and _is_direct_mp4_url(cur_u)
                    if is_mp4_target:
                        hdrs["Range"] = f"bytes=0-{_MP4_PREWARM_HEADER_BYTES - 1}"
                    with self._upstream_request_ctx(r_obj.token, is_prefetch=True, prefetch_gen=cur_gen):
                        resp = sess.get(cur_u, headers=hdrs, timeout=(6.0, 12.0), stream=True, allow_redirects=True)
                    if not self._register_upstream_resp(
                        r_obj.token, resp, is_prefetch=True, prefetch_gen=cur_gen
                    ):
                        try:
                            resp.close()
                        except (OSError, ValueError, requests.RequestException):
                            pass
                        return
                    try:
                        if resp.status_code not in (200, 206):
                            with self._lock:
                                self._sync_health_to_root_locked(
                                    r_obj,
                                    manifest_status=int(resp.status_code),
                                    manifest_error=f"HTTP {resp.status_code}",
                                )
                            return
                        with self._lock:
                            self._sync_health_to_root_locked(
                                r_obj,
                                manifest_status=int(resp.status_code),
                                manifest_error="",
                            )
                        ctype = _normalize_content_type(resp.headers.get("Content-Type") or "").lower()
                        final_u = resp.url or cur_u
                        if is_mp4_target or (
                            hop_idx == 0
                            and not _is_m3u8_url(final_u)
                            and "mpegurl" not in ctype
                            and (
                                _is_direct_mp4_url(final_u)
                                or "video/mp4" in ctype
                                or "video/x-m4v" in ctype
                            )
                        ):
                            self._cache_mp4_header_from_response(
                                r_obj,
                                resp,
                                cur_gen,
                                cache_url=r_obj.url,
                            )
                            return
                        if not _is_m3u8_url(final_u) and "mpegurl" not in ctype:
                            return
                        buf = bytearray()
                        for ch in resp.iter_content(chunk_size=32768):
                            if r_obj.cancelled or r_obj.prefetch_gen != cur_gen:
                                return
                            if ch:
                                buf.extend(ch)
                                if len(buf) >= _MAX_M3U8_BYTES:
                                    break
                        text = buf.decode("utf-8", errors="replace")
                    finally:
                        self._unregister_upstream_resp(r_obj.token, resp)
                        try:
                            resp.close()
                        except (OSError, ValueError, requests.RequestException):
                            _log.debug("close prewarm response failed", exc_info=True)
                    if r_obj.cancelled or r_obj.prefetch_gen != cur_gen:
                        return
                    if (r_obj.public_only or r_obj.is_live) and "#EXT-X-STREAM-INF" in text:
                        text = _prune_live_master_playlist(text)
                    if "#EXT-X-STREAM-INF" in text:
                        bw = _extract_selected_bandwidth_bps(text)
                        if bw > 0:
                            with self._lock:
                                r_obj.selected_bandwidth_bps = bw
                    m_td = _TARGETDURATION_RE.search(text)
                    if m_td:
                        try:
                            td_val = float(m_td.group(1))
                            r_obj.target_duration = td_val
                            if r_obj.root_token:
                                with self._lock:
                                    root_reg = self._streams.get(r_obj.root_token)
                                    if root_reg is not None:
                                        root_reg.target_duration = td_val
                        except ValueError:
                            pass
                    segs: list[str] = []
                    child_pl: list[str] = []
                    signed_keys: list[str] = []
                    init_maps: list[str] = []
                    seen_uris: set[str] = set()

                    def _sign_track(
                        u: str,
                        is_key: bool = False,
                        is_playlist: bool = False,
                        is_init_map: bool = False,
                        _segs: list[str] = segs,
                        _child_pl: list[str] = child_pl,
                        _signed_keys: list[str] = signed_keys,
                        _init_maps: list[str] = init_maps,
                        _seen: set[str] = seen_uris,
                    ) -> str:
                        _seen.add(u)
                        if is_playlist:
                            _child_pl.append(u)
                        elif is_key:
                            _signed_keys.append(u)
                        elif is_init_map:
                            _init_maps.append(u)
                        else:
                            _segs.append(u)
                        return self._seg_proxy_url(r_obj.token, u, is_key=is_key, is_playlist=is_playlist)

                    ad_stats: dict[str, int | float] = {}
                    enc_segs: set[str] = set()
                    raw_kind = _classify_hls_playlist(text)
                    do_ad_strip = bool(r_obj.ad_strip and r_obj.filter_ads and not r_obj.public_only and raw_kind == "vod")
                    rewritten, has_drm = rewrite_m3u8_manifest(
                        text,
                        final_u,
                        sign_url_fn=_sign_track,
                        filter_discontinuity_ads=do_ad_strip,
                        stats_out=ad_stats,
                        validate_public=r_obj.public_only,
                        encrypted_segs_out=enc_segs,
                    )
                    if has_drm or r_obj.cancelled or r_obj.prefetch_gen != cur_gen:
                        return
                    with self._lock:
                        r_obj.encrypted_segments = set(enc_segs)
                        if r_obj.root_token:
                            root_reg = self._streams.get(r_obj.root_token)
                            if root_reg is not None:
                                root_reg.encrypted_segments.update(enc_segs)
                    map_u = init_maps[0] if init_maps else ""
                    if not map_u:
                        m_map = _MAP_URI_RE.search(text)
                        if m_map:
                            map_u = urljoin(final_u, m_map.group(1).strip())
                            if r_obj.public_only and map_u not in seen_uris:
                                _validate_public_url_full(map_u)
                    if map_u:
                        r_obj.init_map_url = map_u
                        if r_obj.root_token:
                            with self._lock:
                                root_reg = self._streams.get(r_obj.root_token)
                                if root_reg is not None:
                                    root_reg.init_map_url = map_u
                    if int(ad_stats.get("ads_stripped_segments") or 0) > 0:
                        with self._lock:
                            r_obj.ads_stripped_segments = int(ad_stats["ads_stripped_segments"])
                            r_obj.ads_stripped_seconds = float(ad_stats.get("ads_stripped_seconds") or 0.0)
                            if r_obj.root_token:
                                root_reg = self._streams.get(r_obj.root_token)
                                if root_reg is not None:
                                    root_reg.ads_stripped_segments = r_obj.ads_stripped_segments
                                    root_reg.ads_stripped_seconds = r_obj.ads_stripped_seconds
                    kind = _classify_hls_playlist(rewritten)
                    if kind == "live":
                        self._mark_live_manifest(r_obj, f"{r_obj.token}|{cur_u}")
                        self._record_live_playlist_segments(r_obj, text, final_u)
                        if r_obj.root_token:
                            root_reg = self._get_stream(r_obj.root_token)
                            if root_reg is not None and root_reg.timeshift_ring is not r_obj.timeshift_ring:
                                self._record_live_playlist_segments(root_reg, text, final_u)
                    elif not r_obj.public_only:
                        self._meta_cache.put(
                            f"{r_obj.token}|{cur_u}",
                            rewritten.encode("utf-8"),
                            "application/vnd.apple.mpegurl; charset=utf-8",
                            pinned=bool(r_obj.is_prewarm),
                        )
                    if kind != "live" and signed_keys:
                        aes128_declared: set[str] = set()
                        for raw_ln in text.splitlines():
                            st_ln = raw_ln.strip()
                            if st_ln.startswith(("#EXT-X-KEY:", "#EXT-X-SESSION-KEY:")):
                                k_attrs = _parse_hls_attrs(st_ln)
                                if k_attrs.get("METHOD", "").upper() == "AES-128":
                                    k_raw_uri = k_attrs.get("URI", "").strip()
                                    if k_raw_uri:
                                        aes128_declared.add(urljoin(final_u, k_raw_uri))
                        aes128_targets = [ku for ku in dict.fromkeys(signed_keys) if ku in aes128_declared]
                        if aes128_targets:
                            self._prefetch_aes128_keys(r_obj, sess, aes128_targets, cur_gen)
                    if segs:
                        r_obj.segments = segs
                        r_obj.seg_index = {u: i for i, u in enumerate(segs)}
                        if r_obj.root_token:
                            with self._lock:
                                root_reg = self._streams.get(r_obj.root_token)
                                if root_reg is not None:
                                    root_reg.segments = list(segs)
                                    root_reg.seg_index = dict(r_obj.seg_index)
                        if kind == "live":
                            with self._lock:
                                if r_obj.cancelled or r_obj.prefetch_gen != cur_gen:
                                    return
                                r_obj.prefetch_gen += 1
                                gen = r_obj.prefetch_gen
                            targets = ([r_obj.init_map_url] if r_obj.init_map_url else []) + segs[-2:]
                            self._schedule_prefetch_urls(r_obj, targets, gen)
                        else:
                            self._prewarm_head_segments(r_obj)
                        return
                    if child_pl:
                        next_pl_u = child_pl[0]
                        stream_inf_pending = False
                        for raw_ln in text.splitlines():
                            st_ln = raw_ln.strip()
                            if not st_ln:
                                continue
                            if st_ln.startswith("#"):
                                if st_ln.startswith("#EXT-X-STREAM-INF:"):
                                    stream_inf_pending = True
                                continue
                            if stream_inf_pending:
                                cand_u = urljoin(final_u, st_ln)
                                if cand_u in child_pl:
                                    next_pl_u = cand_u
                                    break
                                stream_inf_pending = False
                        cur_u = next_pl_u
                        child_reg = self._register_child_stream(r_obj, cur_u)
                        r_obj = child_reg
                        with self._lock:
                            cur_gen = r_obj.prefetch_gen
                    else:
                        return
            except live_catalog.PublicHTTPURLError:
                _log.debug("prewarm stream rejected by public SSRF policy: %s", r_obj.url, exc_info=True)
                with self._lock:
                    self._sync_health_to_root_locked(
                        r_obj,
                        manifest_status=403,
                        manifest_error="Public stream URL rejected",
                    )
            except (OSError, ValueError, requests.RequestException) as exc:
                _log.debug("prewarm stream failed: %s", r_obj.url, exc_info=True)
                with self._lock:
                    if not r_obj.last_manifest_error:
                        self._sync_health_to_root_locked(r_obj, manifest_error=str(exc)[:240])

        try:
            fut = self._prefetch_pool.submit(_prewarm_job)
            self._track_prefetch_future(reg.token, fut)
        except RuntimeError:
            _log.debug("prewarm submit skipped after pool shutdown", exc_info=True)
        return proxy_url

    def _flush_deferred_burst_locked(self, root: str) -> list[tuple[_RegisteredStream, list[str], int]]:
        rem = self._burst_pending_by_root.get(root, 0) - 1
        if rem > 0:
            self._burst_pending_by_root[root] = rem
            return []
        self._burst_pending_by_root.pop(root, None)
        return self._burst_deferred_by_root.pop(root, [])

    def _submit_prefetch_targets(
        self,
        reg: _RegisteredStream,
        targets: list[str],
        gen: int,
        *,
        priority: bool = False,
        track_burst_root: str = "",
        deferred_bg: list[str] | None = None,
    ) -> None:
        if not self.running or reg.cancelled:
            return
        dedup_targets: list[str] = []
        seen_t: set[str] = set()
        for next_u in targets:
            if next_u and next_u not in seen_t:
                seen_t.add(next_u)
                dedup_targets.append(next_u)

        to_submit: list[tuple[str, str]] = []
        immediate_bg: list[str] = []
        cache_ttl = self._stream_cache_ttl(reg)
        with self._lock:
            if self._stopping or reg.cancelled or reg.token not in self._streams or reg.prefetch_gen != gen:
                return
            for next_u in dedup_targets:
                ckey = f"{reg.token}|{next_u}"
                if ckey in self._prefetch_inflight:
                    continue
                if self._seg_cache.get(ckey, ttl=cache_ttl) is not None:
                    continue
                self._prefetch_inflight.add(ckey)
                to_submit.append((next_u, ckey))
            if track_burst_root:
                if to_submit:
                    self._burst_pending_by_root[track_burst_root] = (
                        self._burst_pending_by_root.get(track_burst_root, 0) + len(to_submit)
                    )
                    if deferred_bg:
                        self._burst_deferred_by_root.setdefault(track_burst_root, []).append(
                            (reg, list(deferred_bg), gen)
                        )
                elif deferred_bg:
                    if self._burst_pending_by_root.get(track_burst_root, 0) > 0:
                        self._burst_deferred_by_root.setdefault(track_burst_root, []).append(
                            (reg, list(deferred_bg), gen)
                        )
                    else:
                        immediate_bg = list(deferred_bg)

        target_pool = self._burst_pool if priority else self._prefetch_pool
        for next_u, ckey in to_submit:
            def _fetch_job(
                u=next_u,
                k=ckey,
                r_obj=reg,
                g=gen,
                b_root=track_burst_root,
            ) -> None:
                deferred_to_run: list[tuple[_RegisteredStream, list[str], int]] = []
                try:
                    if r_obj.cancelled or r_obj.prefetch_gen != g:
                        return
                    sess = self._get_http_session(
                        r_obj.proxy, public_only=r_obj.public_only, trusted_proxy=r_obj.trusted_proxy
                    )
                    hdrs = _strip_cross_origin_auth_headers(
                        {"User-Agent": _DEFAULT_UA, **r_obj.headers},
                        r_obj.url,
                        u,
                    )
                    live_edge = r_obj.is_live or r_obj.public_only
                    with self._upstream_request_ctx(r_obj.token, is_prefetch=True, prefetch_gen=g):
                        resp = sess.get(
                            u, headers=hdrs, timeout=(4.0, 10.0) if live_edge else (6.0, 15.0),
                            stream=True, allow_redirects=True,
                        )
                    if not self._register_upstream_resp(
                        r_obj.token, resp, is_prefetch=True, prefetch_gen=g
                    ):
                        try:
                            resp.close()
                        except (OSError, ValueError, requests.RequestException):
                            pass
                        return
                    try:
                        if resp.status_code == 200:
                            buf = bytearray()
                            for ch in resp.iter_content(chunk_size=65536):
                                if r_obj.cancelled or r_obj.prefetch_gen != g:
                                    return
                                if ch:
                                    buf.extend(ch)
                                    if len(buf) > 8 * 1024 * 1024:
                                        return
                            raw_data = bytes(buf)
                            if u in r_obj.encrypted_segments:
                                data = raw_data
                            else:
                                data = strip_disguised_ts_prefix(raw_data)
                            seg_ctype = resp.headers.get("Content-Type") or "video/mp2t"
                            if len(data) < len(raw_data) or urlsplit(u).path.lower().endswith((".ts", ".m2ts")):
                                seg_ctype = "video/mp2t"
                            if not r_obj.cancelled and r_obj.prefetch_gen == g:
                                self._seg_cache.put(k, data, seg_ctype, pinned=bool(r_obj.is_prewarm))
                                if r_obj.is_live or r_obj.public_only:
                                    self._store_timeshift_segment_bytes(r_obj, u, data, seg_ctype)
                    finally:
                        self._unregister_upstream_resp(r_obj.token, resp)
                        try:
                            resp.close()
                        except (OSError, ValueError, requests.RequestException):
                            _log.debug("close prefetched segment response failed", exc_info=True)
                except (OSError, ValueError, requests.RequestException):
                    _log.debug("prefetch segment failed: %s", u, exc_info=True)
                finally:
                    with self._lock:
                        self._prefetch_inflight.discard(k)
                        if b_root:
                            deferred_to_run = self._flush_deferred_burst_locked(b_root)
                if deferred_to_run and self.running and not self._stopping:
                    for d_reg, d_targets, d_gen in deferred_to_run:
                        if not d_reg.cancelled and d_reg.prefetch_gen == d_gen:
                            self._schedule_prefetch_urls(d_reg, d_targets, d_gen)

            try:
                fut = target_pool.submit(_fetch_job)
                self._track_prefetch_future(reg.token, fut)
            except RuntimeError:
                _log.debug("prefetch submit skipped after pool shutdown", exc_info=True)
                deferred_fallback: list[tuple[_RegisteredStream, list[str], int]] = []
                with self._lock:
                    self._prefetch_inflight.discard(ckey)
                    if track_burst_root:
                        deferred_fallback = self._flush_deferred_burst_locked(track_burst_root)
                if deferred_fallback and self.running and not self._stopping:
                    for d_reg, d_targets, d_gen in deferred_fallback:
                        if not d_reg.cancelled and d_reg.prefetch_gen == d_gen:
                            self._schedule_prefetch_urls(d_reg, d_targets, d_gen)

        if immediate_bg and not reg.cancelled and self.running and not self._stopping:
            self._schedule_prefetch_urls(reg, immediate_bg, gen)

    def _schedule_prefetch_urls(self, reg: _RegisteredStream, targets: list[str], gen: int) -> None:
        if not targets or not self.running or reg.cancelled:
            return
        self._submit_prefetch_targets(reg, targets, gen, priority=False)

    def _schedule_prefetch(self, reg: _RegisteredStream, current_seg_url: str) -> None:
        """Seek-aware lookahead prefetcher so FFmpeg reads upcoming chunks from RAM in <1ms.

        VOD warms 4 segments ahead (prioritizing the first 2 segments on startup/far-seek burst
        before the background prefetch queue); live only the next 2 unplayed chunks of the current window.
        """
        idx = reg.seg_index.get(current_seg_url)
        if idx is None or not self.running or reg.cancelled:
            return
        root = reg.root_token or reg.token
        stale_futs: list[object] = []
        stale_socks: list[object] = []
        stale_resps: list[object] = []
        far_seek = False
        deferred_only = False
        with self._lock:
            burst_active = self._burst_pending_by_root.get(root, 0) > 0
            # Abort superseded head/prior prefetches immediately when user seeks far (or jumps past head on resume)
            if (reg.last_seg_idx >= 0 and abs(idx - reg.last_seg_idx) > 3) or (
                not reg.is_live and burst_active and idx >= _STARTUP_BURST_SEGMENTS
            ):
                far_seek = True
                stale_futs, stale_socks, stale_resps = self._pop_prefetch_resources_locked(
                    (reg.token,), bump_gen=True
                )
            elif not reg.is_live and burst_active and idx < _STARTUP_BURST_SEGMENTS:
                # Startup burst for first 2 segments is still in-flight: queue later lookahead behind it
                tail = reg.segments[max(idx + 1, _STARTUP_BURST_SEGMENTS) : idx + 5]
                if tail:
                    self._burst_deferred_by_root.setdefault(root, []).append((reg, list(tail), reg.prefetch_gen))
                deferred_only = True
            reg.last_seg_idx = idx
            gen = reg.prefetch_gen
        if far_seek:
            self._abort_prefetch_resources(stale_futs, stale_socks, stale_resps)
        if deferred_only:
            return
        if reg.is_live:
            self._schedule_prefetch_urls(reg, reg.segments[idx + 1 : idx + 3], gen)
            return
        if far_seek:
            burst_targets = reg.segments[idx + 1 : idx + 1 + _STARTUP_BURST_SEGMENTS]
            bg_targets = reg.segments[idx + 1 + _STARTUP_BURST_SEGMENTS : idx + 5]
            self._submit_prefetch_targets(
                reg,
                burst_targets,
                gen,
                priority=not reg.is_prewarm,
                track_burst_root=root,
                deferred_bg=bg_targets,
            )
            return
        self._schedule_prefetch_urls(reg, reg.segments[idx + 1 : idx + 5], gen)

    def _prewarm_head_segments(self, reg: _RegisteredStream) -> None:
        """Prioritize first 2 media segments (+ fMP4 init map) in startup burst before background prefetch queue."""
        if not reg.segments or not self.running or reg.cancelled:
            return
        root = reg.root_token or reg.token
        burst_targets: list[str] = []
        if reg.init_map_url:
            burst_targets.append(reg.init_map_url)
        for seg_u in reg.segments[:_STARTUP_BURST_SEGMENTS]:
            if seg_u and seg_u not in burst_targets:
                burst_targets.append(seg_u)
        burst_set = set(burst_targets)
        bg_targets = [
            u for u in reg.segments[_STARTUP_BURST_SEGMENTS:_HEAD_PREFETCH_SEGMENTS] if u and u not in burst_set
        ]
        with self._lock:
            gen = reg.prefetch_gen
            use_priority = not reg.is_prewarm
        self._submit_prefetch_targets(
            reg,
            burst_targets,
            gen,
            priority=use_priority,
            track_burst_root=root,
            deferred_bg=bg_targets,
        )

    def _record_live_playlist_segments(self, reg: _RegisteredStream, text: str, base_url: str) -> None:
        """Append seen live media segments into the bounded 48-segment / 64 MB RAM timeshift ring."""
        m_seq = _MEDIA_SEQ_RE.search(text or "")
        base_seq = 0
        if m_seq:
            try:
                base_seq = int(m_seq.group(1))
            except ValueError:
                base_seq = 0
        default_dur = float(reg.target_duration or 4.0)
        pending_dur = default_dur
        parsed: list[tuple[str, float, int]] = []
        seg_idx = 0
        for raw_ln in (text or "").splitlines():
            st = raw_ln.strip()
            if not st:
                continue
            if st.startswith("#EXTINF:"):
                try:
                    pending_dur = max(0.5, float(st.split(":", 1)[1].split(",", 1)[0]))
                except ValueError:
                    pending_dur = default_dur
                continue
            if st.startswith("#"):
                continue
            abs_u = urljoin(base_url, st)
            parsed.append((abs_u, pending_dur, base_seq + seg_idx))
            seg_idx += 1
            pending_dur = default_dur
        if not parsed:
            return
        with self._lock:
            for seg_u, dur, seq_num in parsed:
                existing = reg.timeshift_ring.get(seg_u)
                if existing is None:
                    reg.timeshift_ring[seg_u] = {
                        "dur": float(dur),
                        "seq": int(seq_num),
                        "data": None,
                        "ctype": "video/mp2t",
                        "size": 0,
                    }
                    while len(reg.timeshift_ring) > _TIMESHIFT_MAX_SEGMENTS:
                        _old_u, old_e = reg.timeshift_ring.popitem(last=False)
                        reg.timeshift_ram_bytes = max(0, reg.timeshift_ram_bytes - int(old_e.get("size") or 0))
                else:
                    existing["dur"] = float(dur)
                    if int(existing.get("seq") or 0) == 0 and seq_num > 0:
                        existing["seq"] = int(seq_num)

    def _store_timeshift_segment_bytes(
        self,
        reg: _RegisteredStream,
        seg_url: str,
        data: bytes,
        ctype: str = "video/mp2t",
    ) -> None:
        sz = len(data)
        if sz <= 0 or sz > 8 * 1024 * 1024:
            return
        with self._lock:
            entry = reg.timeshift_ring.get(seg_url)
            if entry is None:
                entry = {
                    "dur": float(reg.target_duration or 4.0),
                    "seq": max(0, int(reg.last_media_seq)),
                    "data": None,
                    "ctype": ctype or "video/mp2t",
                    "size": 0,
                }
                reg.timeshift_ring[seg_url] = entry
            old_sz = int(entry.get("size") or 0)
            entry["data"] = data
            entry["ctype"] = ctype or "video/mp2t"
            entry["size"] = sz
            reg.timeshift_ram_bytes = max(0, reg.timeshift_ram_bytes - old_sz) + sz
            while len(reg.timeshift_ring) > _TIMESHIFT_MAX_SEGMENTS:
                _old_u, old_e = reg.timeshift_ring.popitem(last=False)
                reg.timeshift_ram_bytes = max(0, reg.timeshift_ram_bytes - int(old_e.get("size") or 0))
            if reg.timeshift_ram_bytes > _TIMESHIFT_MAX_BYTES:
                for k_u, k_e in list(reg.timeshift_ring.items()):
                    if k_u == seg_url:
                        continue
                    k_sz = int(k_e.get("size") or 0)
                    if k_sz > 0:
                        k_e["data"] = None
                        k_e["size"] = 0
                        reg.timeshift_ram_bytes = max(0, reg.timeshift_ram_bytes - k_sz)
                    if reg.timeshift_ram_bytes <= _TIMESHIFT_MAX_BYTES:
                        break

    def _synthesize_timeshift_playlist(self, reg: _RegisteredStream, offset_sec: int) -> str | None:
        """Synthesize a sliding HLS media playlist offset backwards by `offset_sec` (15..180) from RAM ring."""
        clamped = max(15, min(180, int(offset_sec)))
        with self._lock:
            items = list(reg.timeshift_ring.items())
            init_map = reg.init_map_url
            td = float(reg.target_duration or 4.0)
        if not items:
            return None
        acc = 0.0
        start_idx = len(items) - 1
        for i in range(len(items) - 1, -1, -1):
            start_idx = i
            acc += float(items[i][1].get("dur") or td or 4.0)
            if acc >= clamped:
                break
        window = items[start_idx : start_idx + 6]
        if len(window) < 3 and len(items) >= 3:
            window = items[max(0, start_idx - (3 - len(window))) : start_idx + 6]
        max_dur = max((float(e.get("dur") or td or 4.0) for _u, e in window), default=td or 4.0)
        target_dur = max(1, int(math.ceil(max_dur)))
        first_seq = int(window[0][1].get("seq") or 0)
        lines = [
            "#EXTM3U",
            "#EXT-X-VERSION:3",
            f"#EXT-X-TARGETDURATION:{target_dur}",
            f"#EXT-X-MEDIA-SEQUENCE:{first_seq}",
        ]
        if init_map:
            lines.append(f'#EXT-X-MAP:URI="{self._seg_proxy_url(reg.token, init_map, is_key=False, is_playlist=False)}"')
        for seg_u, entry in window:
            dur = float(entry.get("dur") or td or 4.0)
            lines.append(f"#EXTINF:{dur:.3f},")
            lines.append(self._seg_proxy_url(reg.token, seg_u, is_key=False, is_playlist=False))
        return "\n".join(lines) + "\n"

    def _sync_health_to_root_locked(
        self,
        reg: _RegisteredStream,
        *,
        seg_err_delta: int = 0,
        reset_seg_err: bool = False,
        manifest_status: int | None = None,
        manifest_error: str | None = None,
        seq_rollback: bool = False,
        media_seq: int | None = None,
    ) -> None:
        """Update health metrics on ``reg`` and propagate them onto its parent ``root_reg``."""
        targets = [reg]
        if reg.root_token:
            root_reg = self._streams.get(reg.root_token)
            if root_reg is not None and root_reg is not reg:
                targets.append(root_reg)
        for target in targets:
            if reset_seg_err:
                target.consecutive_seg_errors = 0
            elif seg_err_delta:
                target.consecutive_seg_errors += int(seg_err_delta)
            if manifest_status is not None:
                target.manifest_http_status = int(manifest_status)
            if manifest_error is not None:
                target.last_manifest_error = str(manifest_error)
            if seq_rollback:
                target.seq_rollbacks += 1
            if media_seq is not None:
                target.last_media_seq = int(media_seq)

    def _get_stream(self, token: str) -> _RegisteredStream | None:
        with self._lock:
            reg = self._streams.get(token)
            if reg is not None:
                now = time.monotonic()
                self._access_seq += 1
                seq = self._access_seq
                reg.last_access_ts = now
                reg.access_seq = seq
                if reg.root_token:
                    root_reg = self._streams.get(reg.root_token)
                    if root_reg is not None:
                        root_reg.last_access_ts = now
                        root_reg.access_seq = seq
            return reg

    def _extract_token(self, proxy_url_or_token: str) -> str:
        raw = str(proxy_url_or_token or "").strip()
        if not raw:
            return ""
        if "://" in raw or "/" in raw:
            parts = [p for p in urlsplit(raw).path.split("/") if p]
            if len(parts) >= 2 and parts[0] in ("stream", "seg", "remux", "audio"):
                return parts[1]
            return ""
        return raw

    def stream_target_duration(self, proxy_url: str) -> float:
        token = self._extract_token(proxy_url)
        reg = self._get_stream(token) if token else None
        return float(reg.target_duration) if reg is not None else 0.0

    def stream_health_hint(self, proxy_url: str) -> dict[str, float | int | str]:
        token = self._extract_token(proxy_url)
        reg = self._get_stream(token) if token else None
        if reg is None:
            return {
                "target_duration": 0.0,
                "consecutive_seg_errors": 0,
                "seq_rollbacks": 0,
                "last_media_seq": -1,
                "selected_bandwidth_bps": 0,
                "measured_bitrate_bps": 0,
                "last_manifest_error": "",
                "manifest_http_status": 0,
                "ads_stripped_segments": 0,
                "ads_stripped_seconds": 0.0,
                "timeshift_buffered_seconds": 0.0,
            }
        with self._lock:
            ts_secs = sum(float(e.get("dur") or reg.target_duration or 4.0) for e in reg.timeshift_ring.values())
            return {
                "target_duration": float(reg.target_duration),
                "consecutive_seg_errors": int(reg.consecutive_seg_errors),
                "seq_rollbacks": int(reg.seq_rollbacks),
                "last_media_seq": int(reg.last_media_seq),
                "selected_bandwidth_bps": int(reg.selected_bandwidth_bps),
                "measured_bitrate_bps": int(reg.measured_bitrate_bps),
                "last_manifest_error": str(reg.last_manifest_error),
                "manifest_http_status": int(reg.manifest_http_status),
                "ads_stripped_segments": int(reg.ads_stripped_segments),
                "ads_stripped_seconds": float(reg.ads_stripped_seconds),
                "timeshift_buffered_seconds": round(float(ts_secs), 1),
            }

    def _sign(self, token: str, target_url: str) -> str:
        msg = f"{token}|{target_url}".encode("utf-8")
        return hmac.new(self._secret, msg, hashlib.sha256).hexdigest()[:24]

    def _verify_sig(self, token: str, target_url: str, sig: str) -> bool:
        expected = self._sign(token, target_url)
        return hmac.compare_digest(expected, str(sig or ""))

    def _seg_proxy_url(self, token: str, abs_url: str, *, is_key: bool = False, is_playlist: bool = False) -> str:
        eff_token = token
        if is_playlist:
            parent_reg = self._get_stream(token)
            if parent_reg is not None:
                child_reg = self._register_child_stream(parent_reg, abs_url)
                eff_token = child_reg.token
        sig = self._sign(eff_token, abs_url)
        fname = _proxy_filename(abs_url, is_key=is_key, is_playlist=is_playlist, is_hls_segment=True)
        return f"http://127.0.0.1:{self.port}/seg/{eff_token}/{fname}?u={quote(abs_url, safe='')}&sig={sig}"

    def _serve_cached_mp4_request(
        self,
        handler: BaseHTTPRequestHandler,
        reg: _RegisteredStream,
        target_url: str,
        *,
        payload: bytes,
        ctype: str,
        meta: tuple[int | None, bool, bool],
        head_only: bool,
    ) -> bool:
        """Serve direct-MP4 requests from the prefetched 512 KB header cache (instant RAM hit or splice)."""
        total_size, accept_ranges, is_complete = meta
        cached_len = len(payload)
        if cached_len <= 0:
            return False
        out_ctype = ctype or "video/mp4"

        if head_only:
            if total_size is None:
                return False
            handler.send_response(200)
            handler.send_header("Content-Type", out_ctype)
            handler.send_header("Content-Length", str(total_size))
            if accept_ranges:
                handler.send_header("Accept-Ranges", "bytes")
            handler.send_header("Cache-Control", "no-store")
            handler.send_header("Connection", "close")
            handler.end_headers()
            return True

        rng_hdr = (handler.headers.get("Range") or "").strip()
        start_b = 0
        end_b = cached_len - 1
        send_206 = False
        need_tail = False
        expected_total: int | None = total_size

        if not rng_hdr:
            if is_complete:
                end_b = cached_len - 1
                expected_total = cached_len
            elif accept_ranges and total_size is not None and total_size > cached_len:
                end_b = total_size - 1
                need_tail = True
                expected_total = total_size
            else:
                return False
        elif rng_hdr.lower().startswith("bytes="):
            spec_raw = rng_hdr[6:].strip()
            if "," in spec_raw or "-" not in spec_raw:
                return False
            s_part, e_part = (p.strip() for p in spec_raw.split("-", 1))
            if not s_part and e_part:
                try:
                    suffix = int(e_part)
                except ValueError:
                    return False
                if suffix <= 0 or not (is_complete and total_size is not None and total_size > 0):
                    return False
                start_b = max(0, total_size - suffix)
                end_b = total_size - 1
                send_206 = True
                expected_total = total_size
            elif s_part and not e_part:
                try:
                    start_b = int(s_part)
                except ValueError:
                    return False
                if start_b < 0 or start_b >= cached_len:
                    return False
                if is_complete and total_size is not None:
                    end_b = total_size - 1
                    send_206 = True
                    expected_total = total_size
                elif accept_ranges and total_size is not None and total_size > cached_len:
                    end_b = total_size - 1
                    need_tail = True
                    send_206 = True
                    expected_total = total_size
                else:
                    return False
            elif s_part and e_part:
                try:
                    start_b = int(s_part)
                    req_end = int(e_part)
                except ValueError:
                    return False
                if start_b < 0 or req_end < start_b:
                    return False
                if total_size is not None:
                    if start_b >= total_size:
                        return False
                    end_b = min(req_end, total_size - 1)
                else:
                    end_b = req_end
                if end_b < cached_len:
                    send_206 = True
                elif start_b < cached_len and accept_ranges and total_size is not None and end_b < total_size:
                    send_206 = True
                    need_tail = True
                else:
                    return False
            else:
                return False
        else:
            return False

        content_length = end_b - start_b + 1
        with self._lock:
            self._seg_hits += 1
            self._sync_health_to_root_locked(reg, reset_seg_err=True)

        handler.send_response(206 if send_206 else 200)
        handler.send_header("Content-Type", out_ctype)
        if accept_ranges or send_206:
            handler.send_header("Accept-Ranges", "bytes")
        if send_206:
            total_str = str(expected_total) if expected_total is not None else "*"
            handler.send_header("Content-Range", f"bytes {start_b}-{end_b}/{total_str}")
        handler.send_header("Content-Length", str(content_length))
        handler.send_header("Cache-Control", "no-store")
        keep_alive = (not need_tail) and (not reg.cancelled) and self._is_handler_server_active(handler)
        handler.send_header("Connection", "keep-alive" if keep_alive else "close")
        if not keep_alive:
            handler.close_connection = True
        handler.end_headers()

        prefix_end = min(end_b, cached_len - 1)
        prefix_bytes = payload[start_b : prefix_end + 1]
        try:
            handler.wfile.write(prefix_bytes)
            if need_tail:
                handler.wfile.flush()
            self._record_bytes(len(prefix_bytes), reg)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            handler.close_connection = True
            return True

        if not need_tail:
            return True
        if reg.cancelled or not self._is_handler_server_active(handler):
            handler.close_connection = True
            return True

        # Seamlessly splice the remaining bytes [cached_len..end_b] from upstream.
        remaining_needed = end_b - cached_len + 1
        if remaining_needed <= 0:
            return True
        if reg.public_only:
            try:
                _validate_public_url_full(target_url)
            except live_catalog.PublicHTTPURLError:
                handler.close_connection = True
                return True
        req_hdrs = _strip_cross_origin_auth_headers(
            {"User-Agent": _DEFAULT_UA, **reg.headers},
            reg.url,
            target_url,
        )
        req_hdrs["Range"] = f"bytes={cached_len}-{end_b}"
        sess = self._get_http_session(reg.proxy, public_only=reg.public_only, trusted_proxy=reg.trusted_proxy)
        tail_resp = None
        try:
            with self._upstream_request_ctx(reg.token):
                tail_resp = sess.get(
                    target_url,
                    headers=req_hdrs,
                    stream=True,
                    timeout=(8.0, 20.0),
                    allow_redirects=True,
                )
            if not self._register_upstream_resp(reg.token, tail_resp):
                handler.close_connection = True
                return True
            if tail_resp.status_code != 206:
                handler.close_connection = True
                return True
            t_cr = (tail_resp.headers.get("Content-Range") or "").strip()
            m_tcr = re.match(r"^\s*bytes\s+(\d+)-(\d+)/(\d+|\*)\s*$", t_cr, re.I)
            if not m_tcr or int(m_tcr.group(1)) != cached_len:
                handler.close_connection = True
                return True
            if expected_total is not None and m_tcr.group(3) != "*" and int(m_tcr.group(3)) != expected_total:
                handler.close_connection = True
                return True
            sent_tail = 0
            for chunk in tail_resp.iter_content(chunk_size=65536):
                if reg.cancelled:
                    handler.close_connection = True
                    return True
                if not chunk:
                    continue
                rem = remaining_needed - sent_tail
                if rem <= 0:
                    break
                out_ch = chunk[:rem] if len(chunk) > rem else chunk
                try:
                    handler.wfile.write(out_ch)
                    sent_tail += len(out_ch)
                    self._record_bytes(len(out_ch), reg)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    handler.close_connection = True
                    return True
            if sent_tail >= remaining_needed and not reg.cancelled:
                self._drain_small_206_and_release(tail_resp)
        except (OSError, ValueError, requests.RequestException, live_catalog.PublicHTTPURLError):
            _log.debug("direct mp4 tail splice interrupted: %s", target_url, exc_info=True)
            handler.close_connection = True
        finally:
            self._flush_recorded_bytes(reg)
            if tail_resp is not None:
                self._unregister_upstream_resp(reg.token, tail_resp)
                try:
                    tail_resp.close()
                except (OSError, ValueError, requests.RequestException):
                    _log.debug("close mp4 tail splice response failed", exc_info=True)
        return True

    def _proxy_request(
        self,
        handler: BaseHTTPRequestHandler,
        reg: _RegisteredStream,
        target_url: str,
        *,
        req_fname: str,
        head_only: bool,
        _playlist_hops: int = 0,
    ) -> None:
        if reg.cancelled:
            handler.close_connection = True
            return
        if reg.is_prewarm:
            with self._lock:
                reg.is_prewarm = False
                if reg.root_token:
                    root_reg = self._streams.get(reg.root_token)
                    if root_reg is not None:
                        root_reg.is_prewarm = False
        cache_ttl = self._stream_cache_ttl(reg)
        is_m3u8_hint = req_fname.endswith(".m3u8") or _is_m3u8_url(target_url)
        is_key_req = req_fname.endswith(".key")
        is_ts_chunk = req_fname.endswith(".ts")
        is_media_seg = (
            not is_m3u8_hint
            and not is_key_req
            and any(req_fname.endswith(ext) for ext in (".ts", ".m2ts", ".m4s", ".mp4", ".m4v", ".m4a", ".aac"))
            and target_url != reg.url
        )
        ckey = f"{reg.token}|{target_url}"

        # Fast-path RAM hit for prefetched direct-MP4 512 KB ftyp+moov headers (HEAD / Range / splice)!
        if target_url == reg.url and not is_m3u8_hint and not is_key_req:
            with self._lock:
                mp4_meta = self._mp4_header_meta.get(ckey)
            if mp4_meta is not None:
                mp4_hit = self._seg_cache.get(ckey, ttl=cache_ttl)
                if mp4_hit is None:
                    with self._lock:
                        self._mp4_header_meta.pop(ckey, None)
                elif self._serve_cached_mp4_request(
                    handler,
                    reg,
                    target_url,
                    payload=mp4_hit[0],
                    ctype=mp4_hit[1],
                    meta=mp4_meta,
                    head_only=head_only,
                ):
                    return

        # Fast-path RAM hit for cached manifests, AES-128 keys, and prefetched media segments!
        if not head_only:
            if is_m3u8_hint or is_key_req:
                if is_key_req:
                    hit = None if reg.is_live else self._meta_cache.get(ckey, ttl=_PREWARM_CACHE_TTL)
                else:
                    with self._lock:
                        is_live_meta = ckey in self._live_meta_keys
                    if reg.public_only or is_live_meta:
                        # Live sliding-window manifests must ALWAYS revalidate upstream, never RAM.
                        hit = None
                    else:
                        hit = self._meta_cache.get(ckey, ttl=cache_ttl)
                if hit is not None:
                    with self._lock:
                        self._meta_hits += 1
                    payload, ctype = hit
                    handler.send_response(200)
                    handler.send_header("Content-Type", ctype)
                    handler.send_header("Content-Length", str(len(payload)))
                    handler.send_header("Cache-Control", "no-store")
                    keep_alive = not reg.cancelled and self._is_handler_server_active(handler)
                    handler.send_header("Connection", "keep-alive" if keep_alive else "close")
                    if not keep_alive:
                        handler.close_connection = True
                    handler.end_headers()
                    try:
                        handler.wfile.write(payload)
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                        handler.close_connection = True
                    return
            elif is_ts_chunk or is_media_seg:
                hit = self._seg_cache.get(ckey, ttl=cache_ttl)
                if hit is None and (reg.is_live or reg.public_only):
                    with self._lock:
                        ts_entry = reg.timeshift_ring.get(target_url)
                        if ts_entry is not None and ts_entry.get("data"):
                            hit = (ts_entry["data"], str(ts_entry.get("ctype") or "video/mp2t"))
                if hit is not None:
                    with self._lock:
                        self._seg_hits += 1
                        self._sync_health_to_root_locked(reg, reset_seg_err=True)
                    payload, ctype = hit
                    if not reg.cancelled:
                        self._schedule_prefetch(reg, target_url)
                    rng_hdr = (handler.headers.get("Range") or "").strip()
                    total_len = len(payload)
                    start_b = 0
                    end_b = total_len - 1
                    send_206 = False
                    if rng_hdr.lower().startswith("bytes=") and total_len > 0:
                        spec = rng_hdr[6:].split(",", 1)[0].strip()
                        if "-" in spec:
                            s_part, e_part = spec.split("-", 1)
                            try:
                                if s_part:
                                    start_b = max(0, min(total_len - 1, int(s_part)))
                                    end_b = min(total_len - 1, int(e_part)) if e_part else (total_len - 1)
                                elif e_part:
                                    suffix = max(1, int(e_part))
                                    start_b = max(0, total_len - suffix)
                                    end_b = total_len - 1
                                if start_b <= end_b:
                                    send_206 = True
                            except ValueError:
                                send_206 = False
                    body_out = payload[start_b : end_b + 1] if send_206 else payload
                    handler.send_response(206 if send_206 else 200)
                    handler.send_header("Content-Type", ctype or "video/mp2t")
                    handler.send_header("Accept-Ranges", "bytes")
                    if send_206:
                        handler.send_header("Content-Range", f"bytes {start_b}-{end_b}/{total_len}")
                    handler.send_header("Content-Length", str(len(body_out)))
                    handler.send_header("Cache-Control", "no-store")
                    keep_alive = not reg.cancelled and self._is_handler_server_active(handler)
                    handler.send_header("Connection", "keep-alive" if keep_alive else "close")
                    if not keep_alive:
                        handler.close_connection = True
                    handler.end_headers()
                    try:
                        handler.wfile.write(body_out)
                        self._record_bytes(len(body_out), reg)
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                        handler.close_connection = True
                    return
                with self._lock:
                    self._seg_misses += 1

        req_hdrs = _strip_cross_origin_auth_headers(
            {"User-Agent": _DEFAULT_UA, **reg.headers},
            reg.url,
            target_url,
        )
        rng = handler.headers.get("Range")
        # Never forward Range when fetching an HLS playlist: CDNs returning 206 would break manifest rewriting!
        if rng and not is_m3u8_hint:
            req_hdrs["Range"] = rng
        sess = self._get_http_session(reg.proxy, public_only=reg.public_only, trusted_proxy=reg.trusted_proxy)
        method = "HEAD" if head_only else "GET"
        resp = None
        last_exc: Exception | None = None
        # Live edge: tight timeouts so one dead segment/playlist cannot stall the sliding window.
        live_edge = reg.is_live or reg.public_only
        if live_edge:
            up_timeout = (2.5, 5.0) if is_m3u8_hint else (4.0, 10.0)
        else:
            up_timeout = (8.0, 20.0)
        is_manifest_req = is_m3u8_hint or target_url == reg.url
        # Full DNS SSRF validation runs inside the proxy worker thread (never on the UI thread)
        # right before opening any upstream request; socket creation re-validates & pins numeric IPs.
        if reg.public_only:
            try:
                try:
                    live_catalog.validate_public_http_url(target_url, resolve_dns=True)
                except TypeError:
                    live_catalog.validate_public_http_url(target_url)
            except live_catalog.PublicHTTPURLError:
                if reg.cancelled:
                    handler.close_connection = True
                    return
                if is_manifest_req:
                    with self._lock:
                        self._sync_health_to_root_locked(
                            reg,
                            manifest_status=403,
                            manifest_error="Public stream URL rejected",
                        )
                try:
                    handler.send_error(403, "Public stream URL rejected")
                except OSError:
                    handler.close_connection = True
                return
        # Retry once transparently on transient upstream disconnect/timeout or 5xx (never retry 404/410)
        for _attempt in range(2):
            if reg.cancelled:
                handler.close_connection = True
                return
            try:
                with self._upstream_request_ctx(reg.token):
                    resp = sess.request(
                        method,
                        target_url,
                        headers=req_hdrs,
                        stream=True,
                        timeout=up_timeout,
                        allow_redirects=True,
                    )
                if reg.cancelled:
                    try:
                        resp.close()
                    except (OSError, ValueError, requests.RequestException):
                        pass
                    handler.close_connection = True
                    return
                if resp.status_code in (404, 410):
                    break
                if resp.status_code >= 500 and _attempt == 0:
                    try:
                        resp.close()
                    except (OSError, ValueError, requests.RequestException):
                        _log.debug("close 5xx upstream response failed", exc_info=True)
                    resp = None
                    continue
                break
            except live_catalog.PublicHTTPURLError:
                if reg.cancelled:
                    handler.close_connection = True
                    return
                if is_manifest_req:
                    with self._lock:
                        self._sync_health_to_root_locked(
                            reg,
                            manifest_status=403,
                            manifest_error="Public stream URL rejected",
                        )
                try:
                    handler.send_error(403, "Public stream URL rejected")
                except OSError:
                    handler.close_connection = True
                return
            except (OSError, ValueError, requests.RequestException) as exc:
                last_exc = exc
                if resp is not None:
                    try:
                        resp.close()
                    except (OSError, ValueError, requests.RequestException):
                        _log.debug("close failed upstream response failed", exc_info=True)
                resp = None
                if reg.cancelled:
                    handler.close_connection = True
                    return
                if "Public egress denied" in str(exc):
                    break
                _log.debug("upstream proxy request failed: %s", target_url, exc_info=True)
        if reg.cancelled:
            if resp is not None:
                try:
                    resp.close()
                except (OSError, ValueError, requests.RequestException):
                    pass
            handler.close_connection = True
            return
        if resp is None:
            with self._lock:
                self._sync_health_to_root_locked(
                    reg,
                    seg_err_delta=1,
                    manifest_status=502 if is_manifest_req else None,
                    manifest_error=str(last_exc or "Upstream fetch failed")[:240] if is_manifest_req else None,
                )
            try:
                handler.send_error(502, f"Upstream fetch failed: {last_exc}")
            except OSError:
                handler.close_connection = True
            return

        if not self._register_upstream_resp(reg.token, resp):
            try:
                resp.close()
            except (OSError, ValueError, requests.RequestException):
                pass
            handler.close_connection = True
            return
        try:
            if resp.status_code >= 400:
                with self._lock:
                    self._sync_health_to_root_locked(
                        reg,
                        seg_err_delta=1,
                        manifest_status=int(resp.status_code) if is_manifest_req else None,
                        manifest_error=f"HTTP {resp.status_code}" if is_manifest_req else None,
                    )
            elif resp.status_code in (200, 206):
                with self._lock:
                    self._sync_health_to_root_locked(
                        reg,
                        reset_seg_err=True,
                        manifest_status=int(resp.status_code) if is_manifest_req else None,
                        manifest_error="" if is_manifest_req else None,
                    )
            norm_ctype = _normalize_content_type(resp.headers.get("Content-Type") or "")
            ctype = norm_ctype.lower()
            final_url_now = resp.url or target_url
            final_path_low = (urlsplit(final_url_now).path or "").lower()
            is_concrete_seg = any(final_path_low.endswith(ext) for ext in _CONCRETE_MEDIA_EXTS)
            is_radio_pl_hint = (
                final_path_low.endswith((".pls", ".m3u", ".xspf", ".asx"))
                or "scpls" in ctype
                or "x-mpegurl" in ctype
                or "xspf+xml" in ctype
                or "x-ms-asf" in ctype
                or "x-ms-wax" in ctype
                or "x-ms-asx" in ctype
            )
            is_m3u8 = (
                not is_concrete_seg
                and (
                    is_m3u8_hint
                    or _is_m3u8_url(final_url_now)
                    or "mpegurl" in ctype
                    or "m3u8" in ctype
                    or "m3u" in ctype
                )
            )
            if is_concrete_seg and ("mpegurl" in ctype or "m3u8" in ctype):
                is_m3u8 = True

            def _serve_rewritten_manifest(buf: bytearray) -> None:
                if reg.cancelled:
                    handler.close_connection = True
                    return
                text = buf.decode("utf-8", errors="replace")
                if reg.public_only and "#EXT-X-STREAM-INF" in text:
                    text = _prune_live_master_playlist(text)
                base_u = resp.url or target_url
                m_td = _TARGETDURATION_RE.search(text)
                if m_td:
                    try:
                        td_val = float(m_td.group(1))
                        reg.target_duration = td_val
                        if reg.root_token:
                            with self._lock:
                                root_reg = self._streams.get(reg.root_token)
                                if root_reg is not None:
                                    root_reg.target_duration = td_val
                    except ValueError:
                        pass
                seg_urls_ordered: list[str] = []
                init_map_urls: list[str] = []
                seen_uris: set[str] = set()

                def _sign_and_track(
                    u: str,
                    is_key: bool = False,
                    is_playlist: bool = False,
                    is_init_map: bool = False,
                ) -> str:
                    seen_uris.add(u)
                    if is_init_map:
                        init_map_urls.append(u)
                    elif not is_key and not is_playlist:
                        seg_urls_ordered.append(u)
                    return self._seg_proxy_url(reg.token, u, is_key=is_key, is_playlist=is_playlist)

                ad_stats: dict[str, int | float] = {}
                enc_segs: set[str] = set()
                raw_kind = _classify_hls_playlist(text)
                do_ad_strip = bool(reg.ad_strip and reg.filter_ads and not reg.public_only and raw_kind == "vod")
                try:
                    rewritten, has_drm = rewrite_m3u8_manifest(
                        text,
                        base_u,
                        sign_url_fn=_sign_and_track,
                        filter_discontinuity_ads=do_ad_strip,
                        stats_out=ad_stats,
                        validate_public=reg.public_only,
                        encrypted_segs_out=enc_segs,
                    )
                    with self._lock:
                        reg.encrypted_segments = set(enc_segs)
                        if reg.root_token:
                            root_reg = self._streams.get(reg.root_token)
                            if root_reg is not None:
                                root_reg.encrypted_segments.update(enc_segs)
                    map_u = init_map_urls[0] if init_map_urls else ""
                    if not map_u:
                        m_map = _MAP_URI_RE.search(text)
                        if m_map:
                            map_u = urljoin(base_u, m_map.group(1).strip())
                            if reg.public_only and map_u not in seen_uris:
                                live_catalog.validate_public_http_url(map_u)
                    if map_u:
                        reg.init_map_url = map_u
                        if reg.root_token:
                            with self._lock:
                                root_reg = self._streams.get(reg.root_token)
                                if root_reg is not None:
                                    root_reg.init_map_url = map_u
                except live_catalog.PublicHTTPURLError:
                    with self._lock:
                        self._sync_health_to_root_locked(
                            reg,
                            manifest_status=403,
                            manifest_error="Public stream child URL rejected",
                        )
                    handler.send_error(403, "Public stream child URL rejected")
                    return
                if has_drm:
                    with self._lock:
                        self._sync_health_to_root_locked(
                            reg,
                            manifest_status=422,
                            manifest_error="DRM-protected stream is not supported",
                        )
                    handler.send_error(422, "DRM-protected stream is not supported")
                    return
                if int(ad_stats.get("ads_stripped_segments") or 0) > 0:
                    with self._lock:
                        reg.ads_stripped_segments = int(ad_stats["ads_stripped_segments"])
                        reg.ads_stripped_seconds = float(ad_stats.get("ads_stripped_seconds") or 0.0)
                        if reg.root_token:
                            root_reg = self._streams.get(reg.root_token)
                            if root_reg is not None:
                                root_reg.ads_stripped_segments = reg.ads_stripped_segments
                                root_reg.ads_stripped_seconds = reg.ads_stripped_seconds
                if "#EXT-X-STREAM-INF" in rewritten:
                    bw = _extract_selected_bandwidth_bps(rewritten)
                    if bw > 0:
                        with self._lock:
                            reg.selected_bandwidth_bps = bw
                kind = _classify_hls_playlist(rewritten)
                if kind == "live":
                    m_seq = _MEDIA_SEQ_RE.search(text)
                    if m_seq:
                        try:
                            seq = int(m_seq.group(1))
                        except ValueError:
                            seq = -1
                        if seq >= 0:
                            with self._lock:
                                rolled_back = reg.last_media_seq >= 0 and seq < reg.last_media_seq
                                if rolled_back:
                                    reg.prefetch_gen += 1
                                    if "#EXT-X-DISCONTINUITY" not in rewritten:
                                        idx_inf = rewritten.find("#EXTINF:")
                                        if idx_inf >= 0:
                                            rewritten = (
                                                rewritten[:idx_inf]
                                                + "#EXT-X-DISCONTINUITY\n"
                                                + rewritten[idx_inf:]
                                            )
                                self._sync_health_to_root_locked(
                                    reg,
                                    seq_rollback=rolled_back,
                                    media_seq=seq,
                                )
                if seg_urls_ordered and not reg.cancelled:
                    reg.segments = seg_urls_ordered
                    reg.seg_index = {u: i for i, u in enumerate(seg_urls_ordered)}
                    if kind == "live":
                        # Sliding window advanced: abort stale-window prefetch jobs and only
                        # warm the newest 1~2 segments (plus init map if fMP4) so old chunks never flood the pool.
                        with self._lock:
                            reg.prefetch_gen += 1
                            gen = reg.prefetch_gen
                        targets = ([reg.init_map_url] if reg.init_map_url else []) + seg_urls_ordered[-2:]
                        self._schedule_prefetch_urls(reg, targets, gen)
                    else:
                        self._prewarm_head_segments(reg)
                body = rewritten.encode("utf-8")
                if kind == "live":
                    self._mark_live_manifest(reg, ckey)
                    self._record_live_playlist_segments(reg, text, base_u)
                elif not reg.public_only:
                    self._meta_cache.put(ckey, body, "application/vnd.apple.mpegurl; charset=utf-8")
                if reg.cancelled or not self._is_handler_server_active(handler):
                    handler.close_connection = True
                    return
                handler.send_response(200)
                handler.send_header("Content-Type", "application/vnd.apple.mpegurl; charset=utf-8")
                handler.send_header("Content-Length", str(len(body)))
                handler.send_header("Cache-Control", "no-store, no-cache" if kind == "live" else "no-store")
                keep_alive = not reg.cancelled and self._is_handler_server_active(handler)
                handler.send_header("Connection", "keep-alive" if keep_alive else "close")
                if not keep_alive:
                    handler.close_connection = True
                handler.end_headers()
                try:
                    handler.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    handler.close_connection = True
                except OSError:
                    _log.debug("manifest client write error", exc_info=True)
                    handler.close_connection = True

            def _follow_radio_playlist(cand_url: str) -> bool:
                if not cand_url or _playlist_hops >= 2 or reg.cancelled:
                    return False
                if reg.public_only:
                    try:
                        live_catalog.validate_public_http_url(cand_url)
                    except live_catalog.PublicHTTPURLError:
                        return False
                self._unregister_upstream_resp(reg.token, resp)
                try:
                    resp.close()
                except (OSError, ValueError, requests.RequestException):
                    pass
                next_fname = _proxy_filename(cand_url, is_hls_segment=False)
                self._proxy_request(
                    handler,
                    reg,
                    cand_url,
                    req_fname=next_fname,
                    head_only=head_only,
                    _playlist_hops=_playlist_hops + 1,
                )
                return True

            prefetched_non_m3u8: bytes | None = None
            prefetched_iter = None
            if (is_m3u8 or is_radio_pl_hint) and not head_only and resp.status_code in (200, 206):
                pl_iter = resp.iter_content(chunk_size=4096)
                pl_first = next(pl_iter, b"")
                if reg.cancelled:
                    handler.close_connection = True
                    return
                pl_head = pl_first.lstrip(b"\xef\xbb\xbf \t\r\n") if pl_first else b""
                if pl_head.startswith(b"#EXTM3U"):
                    buf = bytearray(pl_first[:_MAX_M3U8_BYTES])
                    if len(buf) < _MAX_M3U8_BYTES:
                        for ch in pl_iter:
                            if reg.cancelled:
                                handler.close_connection = True
                                return
                            if ch:
                                buf.extend(ch)
                                if len(buf) >= _MAX_M3U8_BYTES:
                                    del buf[_MAX_M3U8_BYTES:]
                                    break
                    _serve_rewritten_manifest(buf)
                    return
                pl_head_low = pl_head.lower()
                if (
                    pl_head_low.startswith(b"[playlist]")
                    or _is_xml_radio_playlist_bytes(pl_head)
                    or (
                        is_radio_pl_hint
                        and pl_head
                        and (b"http://" in pl_head_low or b"https://" in pl_head_low)
                    )
                ):
                    pl_buf = bytearray(pl_first[:65536])
                    if len(pl_buf) < 65536:
                        for ch in pl_iter:
                            if reg.cancelled:
                                handler.close_connection = True
                                return
                            if ch:
                                pl_buf.extend(ch)
                                if len(pl_buf) >= 65536:
                                    break
                    next_u = _extract_radio_playlist_url(bytes(pl_buf), final_url_now)
                    if next_u and _follow_radio_playlist(next_u):
                        return
                # Not actually an HLS/radio playlist (e.g. binary media mislabeled by upstream):
                # fall through and stream it directly without corrupting bytes!
                prefetched_non_m3u8 = pl_first
                prefetched_iter = pl_iter

            if is_key_req and not head_only and resp.status_code == 200:
                key_buf = bytearray()
                for ch in resp.iter_content(chunk_size=4096):
                    if reg.cancelled:
                        handler.close_connection = True
                        return
                    if ch:
                        key_buf.extend(ch)
                        if len(key_buf) >= 4096:
                            break
                key_bytes = bytes(key_buf[:4096])
                cc_low = (resp.headers.get("Cache-Control") or "").lower()
                key_no_cache = (
                    reg.is_live
                    or "no-store" in cc_low
                    or "no-cache" in cc_low
                    or "max-age=0" in cc_low
                )
                if len(key_bytes) == 16 and not key_no_cache:
                    self._meta_cache.put(ckey, key_bytes, "application/octet-stream")
                handler.send_response(200)
                handler.send_header("Content-Type", "application/octet-stream")
                handler.send_header("Content-Length", str(len(key_bytes)))
                handler.send_header("Cache-Control", "no-store")
                keep_alive = not reg.cancelled and self._is_handler_server_active(handler)
                handler.send_header("Connection", "keep-alive" if keep_alive else "close")
                if not keep_alive:
                    handler.close_connection = True
                handler.end_headers()
                try:
                    handler.wfile.write(key_bytes)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    handler.close_connection = True
                except OSError:
                    _log.debug("key client write error", exc_info=True)
                    handler.close_connection = True
                return

            if (is_ts_chunk or is_media_seg) and not head_only and not reg.cancelled:
                self._schedule_prefetch(reg, target_url)

            if head_only:
                handler.send_response(resp.status_code)
                for hname in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
                    val = resp.headers.get(hname)
                    if val is not None:
                        handler.send_header(hname, val)
                handler.send_header("Cache-Control", "no-store")
                handler.send_header("Connection", "close")
                handler.end_headers()
                return

            has_icy = any(str(k).lower().startswith("icy-") for k in resp.headers.keys())
            is_audio_stream = (
                ctype.startswith("audio/")
                or "application/ogg" in ctype
                or has_icy
                or req_fname.lower().endswith((".mp3", ".aac", ".aacp", ".ogg", ".oga", ".opus", ".flac", ".wav", ".weba"))
            )
            is_ts_chunk = req_fname.endswith(".ts") and not is_audio_stream
            has_upstream_cl = resp.headers.get("Content-Length") is not None
            # Low-latency 4 KiB reads for continuous live radio / unknown-length streams so
            # 48-128 kbps audio sends HTTP 200 + first audio frames in <0.3s instead of 4-11s!
            live_stream_low_latency = is_audio_stream or (
                not has_upstream_cl and not is_ts_chunk and not is_media_seg
            )
            stream_chunk_size = 4096 if live_stream_low_latency else 65536
            if prefetched_iter is not None:
                it = prefetched_iter
                first = prefetched_non_m3u8 or b""
            else:
                it = resp.iter_content(chunk_size=stream_chunk_size)
                first = next(it, b"")
            if reg.cancelled:
                handler.close_connection = True
                return
            if first and first.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"#EXTM3U"):
                if reg.public_only and resp.status_code == 206:
                    handler.send_error(403, "Partial HLS manifest rejected")
                    return
                buf = bytearray(first[:_MAX_M3U8_BYTES])
                if len(buf) < _MAX_M3U8_BYTES:
                    for ch in it:
                        if reg.cancelled:
                            handler.close_connection = True
                            return
                        if ch:
                            buf.extend(ch)
                            if len(buf) >= _MAX_M3U8_BYTES:
                                del buf[_MAX_M3U8_BYTES:]
                                break
                _serve_rewritten_manifest(buf)
                return
            first_head = first.lstrip(b"\xef\xbb\xbf \t\r\n") if first else b""
            if first_head and (
                first_head.lower().startswith(b"[playlist]")
                or _is_xml_radio_playlist_bytes(first_head)
            ):
                pl_buf = bytearray(first[:65536])
                if len(pl_buf) < 65536:
                    for ch in it:
                        if reg.cancelled:
                            handler.close_connection = True
                            return
                        if ch:
                            pl_buf.extend(ch)
                            if len(pl_buf) >= 65536:
                                break
                next_u = _extract_radio_playlist_url(bytes(pl_buf), final_url_now)
                if next_u and _follow_radio_playlist(next_u):
                    return
            if (
                reg.public_only
                and resp.status_code in (200, 206)
                and not has_icy
                and ("text/html" in ctype or "application/xhtml" in ctype)
            ):
                with self._lock:
                    self._sync_health_to_root_locked(
                        reg,
                        seg_err_delta=1,
                        manifest_status=502,
                        manifest_error="Upstream returned HTML instead of media stream",
                    )
                handler.send_error(502, "Upstream returned HTML instead of media stream")
                return
            stripped_delta = 0
            out_content_range = resp.headers.get("Content-Range")
            is_range_from_start = resp.status_code == 200 or bool(
                re.match(r"^\s*bytes\s+0-", str(out_content_range or ""), re.I)
            )
            if is_ts_chunk and first and is_range_from_start and target_url not in reg.encrypted_segments:
                if not _is_untouched_media_header(first) and len(first) < _TS_MIN_PROBE_BYTES:
                    probe_buf = bytearray(first)
                    while len(probe_buf) < _TS_MIN_PROBE_BYTES:
                        if reg.cancelled:
                            handler.close_connection = True
                            return
                        nxt = next(it, b"")
                        if not nxt:
                            break
                        probe_buf.extend(nxt)
                    first = bytes(probe_buf)
                cleaned = strip_disguised_ts_prefix(first)
                stripped_delta = len(first) - len(cleaned)
                first = cleaned

            status_to_send = resp.status_code
            if stripped_delta > 0 and status_to_send == 206:
                m_cr = re.match(
                    r"^\s*bytes\s+(\d+)-(\d+)/(\d+|\*)\s*$",
                    str(out_content_range or ""),
                    re.I,
                )
                if m_cr:
                    cr_start = int(m_cr.group(1))
                    cr_end = int(m_cr.group(2))
                    cr_total_raw = m_cr.group(3)
                    new_end = cr_end - stripped_delta
                    if cr_start == 0 and cr_total_raw != "*" and int(cr_total_raw) - 1 == cr_end:
                        status_to_send = 200
                        out_content_range = None
                    elif new_end >= cr_start:
                        if cr_total_raw == "*":
                            new_total = "*"
                        else:
                            new_total_i = int(cr_total_raw) - stripped_delta
                            new_total = str(new_total_i) if new_total_i > new_end else "*"
                        out_content_range = f"bytes {cr_start}-{new_end}/{new_total}"
                    else:
                        status_to_send = 200
                        out_content_range = None
                else:
                    status_to_send = 200
                    out_content_range = None

            handler.send_response(status_to_send)
            if is_ts_chunk:
                handler.send_header("Content-Type", "video/mp2t")
            elif req_fname.endswith(".key"):
                handler.send_header("Content-Type", "application/octet-stream")
            elif norm_ctype:
                handler.send_header("Content-Type", norm_ctype)

            raw_cl = resp.headers.get("Content-Length")
            has_known_cl = False
            expected_cl = -1
            if raw_cl is not None:
                try:
                    cl_val = max(0, int(raw_cl) - stripped_delta)
                    handler.send_header("Content-Length", str(cl_val))
                    has_known_cl = True
                    expected_cl = cl_val
                except ValueError:
                    pass
            if out_content_range is not None:
                handler.send_header("Content-Range", out_content_range)
            accept_ranges = resp.headers.get("Accept-Ranges")
            if accept_ranges is not None:
                handler.send_header("Accept-Ranges", accept_ranges)
            handler.send_header("Cache-Control", "no-store")
            keep_alive = has_known_cl and not reg.cancelled and self._is_handler_server_active(handler)
            handler.send_header("Connection", "keep-alive" if keep_alive else "close")
            if not keep_alive:
                handler.close_connection = True
            handler.end_headers()

            capture_ts_ring = (
                (is_ts_chunk or is_media_seg)
                and not is_audio_stream
                and (reg.is_live or reg.public_only)
                and resp.status_code == 200
                and not rng
            )
            ring_buf = bytearray() if capture_ts_ring else None
            ring_ctype = "video/mp2t" if is_ts_chunk else (norm_ctype or "video/mp2t")

            written = 0
            if first:
                try:
                    handler.wfile.write(first)
                    if live_stream_low_latency:
                        handler.wfile.flush()
                    written += len(first)
                    self._record_bytes(len(first), reg)
                    if ring_buf is not None:
                        if len(ring_buf) + len(first) <= 8 * 1024 * 1024:
                            ring_buf.extend(first)
                        else:
                            ring_buf = None
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    handler.close_connection = True
                    return
                except OSError:
                    _log.debug("proxy first chunk client write error", exc_info=True)
                    handler.close_connection = True
                    return
            for chunk in it:
                if reg.cancelled:
                    handler.close_connection = True
                    return
                if not chunk:
                    continue
                try:
                    handler.wfile.write(chunk)
                    if live_stream_low_latency:
                        handler.wfile.flush()
                    written += len(chunk)
                    self._record_bytes(len(chunk), reg)
                    if ring_buf is not None:
                        if len(ring_buf) + len(chunk) <= 8 * 1024 * 1024:
                            ring_buf.extend(chunk)
                        else:
                            ring_buf = None
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    handler.close_connection = True
                    return
                except OSError:
                    _log.debug("proxy chunk client write error", exc_info=True)
                    handler.close_connection = True
                    return
            if ring_buf is not None and len(ring_buf) > 0 and (not has_known_cl or written == expected_cl):
                self._store_timeshift_segment_bytes(reg, target_url, bytes(ring_buf), ring_ctype)
            # Guard HTTP/1.1 Keep-Alive framing if upstream ended short of declared Content-Length
            if has_known_cl and written != expected_cl:
                handler.close_connection = True
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            handler.close_connection = True
        except (OSError, ValueError, requests.RequestException):
            _log.debug("upstream proxy stream interrupted: %s", target_url, exc_info=True)
            handler.close_connection = True
        finally:
            self._flush_recorded_bytes(reg)
            self._unregister_upstream_resp(reg.token, resp)
            try:
                resp.close()
            except (OSError, ValueError, requests.RequestException):
                _log.debug("close upstream response failed", exc_info=True)
