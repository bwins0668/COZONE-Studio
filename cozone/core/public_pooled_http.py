"""In-process 64x64 SSRF-pinned zero-cookie pooled HTTP metadata transport.

Drop-in compatible with ``cozone.core.aggregation_http.fetch_document``:
- Returns ``MetadataResponse`` with identical fields and raises
  ``MediaTransportError`` / ``MediaCancelled``.
- Eliminates subprocess spawning and the 4-worker semaphore ceiling by sharing
  a thread-safe 64x64 ``requests`` / ``urllib3`` keep-alive connection pool.
- Resolves DNS once per hop and pins TCP sockets strictly to validated numeric
  public IP addresses (blocking loopback, private, link-local, CGNAT,
  multicast, reserved, site-local/transition IPv6, obfuscated IPv4 literals,
  and DNS rebinding) while preserving TLS SNI ``server_hostname`` and strict
  certificate verification for the original hostname.
- Never stores or transmits cookies across requests or redirects.
- Manually follows bounded redirects (<= 10 hops), rejecting ``HTTPS -> HTTP``
  protocol downgrades and re-validating SSRF on every hop.
- Streams responses with strict ``max_bytes``, ``binary_prefix``, total
  ``timeout`` & ``io_timeout`` bounds, and active socket abort on ``cancel``.
- Performs zero network, socket, SSL, or thread initialization at import time.
"""
from __future__ import annotations

import atexit
import base64
from collections import OrderedDict
from email.utils import parsedate_to_datetime
import hashlib
import http.cookiejar
import ipaddress
import math
import re
import socket
import ssl
import sys
import threading
import time
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit
import zlib

from .. import __version__
from .media_transport import (
    MAX_METADATA_BYTES,
    MAX_USER_AGENT_BYTES,
    PREFIX_BYTES,
    MediaCancelled,
    MediaTransportError,
    MetadataResponse,
    _SAFE_HEADERS,
    _payload_mime,
    _size,
    _timeout,
    _user_agent,
)

POOL_CONNECTIONS = 64
POOL_MAXSIZE = 64
MAX_REDIRECTS = 10
MAX_RATE_RETRIES = 1
MAX_RETRY_AFTER = 3.0
_MAX_CACHED_PROXY_SESSIONS = 8
_READ_CHUNK_BYTES = 16384

_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_NAT64_WELL_KNOWN = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL_USE = ipaddress.ip_network("64:ff9b:1::/48")
_IPV4_BENCHMARK_NET = ipaddress.ip_network("198.18.0.0/15")
_OBFUSCATED_IPV4_RE = re.compile(
    r"^(?:0[xX][0-9a-fA-F]+|[0-9]+)(?:\.(?:0[xX][0-9a-fA-F]+|[0-9]+)){0,3}$"
)
_BLOCKED_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".lan")

_SESSION_LOCK = threading.Lock()
_HTTP_STACK_LOCK = threading.Lock()
_HTTP_STACK: dict[str, object] | None = None
_DIRECT_SESSION: object | None = None
_PROXY_SESSIONS: OrderedDict[str, object] = OrderedDict()

_SSL_CTX_LOCK = threading.Lock()
_TRACKED_SSL_CTX: ssl.SSLContext | None = None

_HOP_CTX = threading.local()


# ---------------------------------------------------------------------------
# Cancellation & active socket abort
# ---------------------------------------------------------------------------

def _is_cancelled(cancel) -> bool:
    """Return True when any supported cancel signal has fired."""
    if cancel is None:
        return False
    try:
        if callable(cancel):
            return bool(cancel())
        if hasattr(cancel, "is_set"):
            attr = cancel.is_set
            return bool(attr() if callable(attr) else attr)
        if hasattr(cancel, "is_cancelled"):
            attr = cancel.is_cancelled
            return bool(attr() if callable(attr) else attr)
        if hasattr(cancel, "cancelled"):
            attr = cancel.cancelled
            return bool(attr() if callable(attr) else attr)
        return bool(cancel)
    except Exception:
        return True


def _check_budget(cancel, deadline: float) -> None:
    if _is_cancelled(cancel):
        raise MediaCancelled("媒体请求已取消")
    if time.monotonic() >= deadline:
        raise MediaTransportError("媒体请求超过总时限")


def _abort_socket(sock: object | None) -> None:
    """Immediately interrupt a blocked connect/handshake/read via SHUT_RDWR + close."""
    if sock is None:
        return
    inner = getattr(sock, "socket", None)
    if inner is not None and inner is not sock and hasattr(inner, "close"):
        _abort_socket(inner)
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


class _RequestTracker:
    """Per-request active socket registry bridging ProbeCancelToken and _CancelMonitor."""

    def __init__(self, cancel, deadline: float) -> None:
        self._cancel = cancel
        self._deadline = float(deadline)
        self._has_socket_reg = callable(getattr(cancel, "register_socket", None)) and callable(
            getattr(cancel, "unregister_socket", None)
        )
        self._lock = threading.Lock()
        self._sockets: dict[int, object] = {}
        self.aborted_reason: str | None = None

    def is_cancelled(self) -> bool:
        return self.aborted_reason == "cancel" or _is_cancelled(self._cancel)

    def is_timed_out(self) -> bool:
        return self.aborted_reason == "timeout" or time.monotonic() >= self._deadline

    def register_socket(self, sock: object | None) -> bool:
        if sock is None:
            return not self.is_cancelled() and not self.is_timed_out()
        if _is_cancelled(self._cancel):
            with self._lock:
                self.aborted_reason = self.aborted_reason or "cancel"
            _abort_socket(sock)
            return False
        if time.monotonic() >= self._deadline:
            with self._lock:
                self.aborted_reason = self.aborted_reason or "timeout"
            _abort_socket(sock)
            return False
        if self._has_socket_reg:
            try:
                if not self._cancel.register_socket(sock):
                    with self._lock:
                        self.aborted_reason = self.aborted_reason or "cancel"
                    return False
            except Exception:
                with self._lock:
                    self.aborted_reason = self.aborted_reason or "cancel"
                _abort_socket(sock)
                return False
        abort_now = False
        with self._lock:
            if self.aborted_reason is not None:
                abort_now = True
            else:
                self._sockets[id(sock)] = sock
        if abort_now:
            if self._has_socket_reg:
                try:
                    self._cancel.unregister_socket(sock)
                except Exception:
                    pass
            _abort_socket(sock)
            return False
        return True

    def unregister_socket(self, sock: object | None) -> None:
        if sock is None:
            return
        with self._lock:
            self._sockets.pop(id(sock), None)
        if self._has_socket_reg:
            try:
                self._cancel.unregister_socket(sock)
            except Exception:
                pass

    def abort_all(self, reason: str) -> None:
        with self._lock:
            if self.aborted_reason is None:
                self.aborted_reason = reason
            sockets = list(self._sockets.values())
            self._sockets.clear()
        for sock in sockets:
            if self._has_socket_reg:
                try:
                    self._cancel.unregister_socket(sock)
                except Exception:
                    pass
            _abort_socket(sock)

    def cleanup(self) -> None:
        with self._lock:
            sockets = list(self._sockets.values())
            self._sockets.clear()
        if self._has_socket_reg:
            for sock in sockets:
                try:
                    self._cancel.unregister_socket(sock)
                except Exception:
                    pass


class _CancelMonitor:
    """Lazy daemon monitor aborting blocked sockets when cancel or deadline triggers."""

    _POLL_INTERVAL = 0.02
    _IDLE_EXIT_SECONDS = 2.0

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._entries: dict[int, _RequestTracker] = {}
        self._thread: threading.Thread | None = None
        self._stop_requested = False

    def add(self, tracker: _RequestTracker) -> None:
        with self._cond:
            self._stop_requested = False
            self._entries[id(tracker)] = tracker
            if self._thread is None or not self._thread.is_alive():
                thread = threading.Thread(
                    target=self._run,
                    name="COZONE-pooled-http-watch",
                    daemon=True,
                )
                self._thread = thread
                thread.start()
            self._cond.notify()

    def remove(self, tracker: _RequestTracker) -> None:
        with self._cond:
            self._entries.pop(id(tracker), None)

    def stop(self) -> None:
        with self._cond:
            self._stop_requested = True
            trackers = list(self._entries.values())
            self._entries.clear()
            thread = self._thread
            self._cond.notify_all()
        for tracker in trackers:
            tracker.abort_all("cancel")
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=0.5)

    def _run(self) -> None:
        idle_since: float | None = None
        while True:
            with self._cond:
                if self._stop_requested:
                    self._thread = None
                    return
                if not self._entries:
                    now = time.monotonic()
                    if idle_since is None:
                        idle_since = now
                    remaining = self._IDLE_EXIT_SECONDS - (now - idle_since)
                    if remaining <= 0:
                        self._thread = None
                        return
                    self._cond.wait(timeout=min(0.25, remaining))
                    continue
                idle_since = None
                snapshot = list(self._entries.values())
            now = time.monotonic()
            for tracker in snapshot:
                if _is_cancelled(tracker._cancel):
                    tracker.abort_all("cancel")
                elif now >= tracker._deadline:
                    tracker.abort_all("timeout")
            with self._cond:
                if not self._stop_requested and self._entries:
                    self._cond.wait(timeout=self._POLL_INTERVAL)


_CANCEL_MONITOR = _CancelMonitor()


# ---------------------------------------------------------------------------
# Strict URL, SSRF public-IP, DNS resolution & loopback proxy validation
# ---------------------------------------------------------------------------

def _parse_obfuscated_ipv4_literal(host: str) -> ipaddress.IPv4Address:
    """Parse POSIX/inet_aton numeric IPv4 spellings (hex, octal, decimal int, short dotted)."""
    parts = host.split(".")
    nums: list[int] = []
    for part in parts:
        if part.startswith(("0x", "0X")):
            val = int(part, 16)
        elif len(part) > 1 and part.startswith("0"):
            if any(ch not in "01234567" for ch in part):
                raise MediaTransportError("媒体URL主机名无效")
            val = int(part, 8)
        else:
            val = int(part, 10)
        if val < 0:
            raise MediaTransportError("媒体URL主机名无效")
        nums.append(val)
    if len(nums) == 1:
        if nums[0] > 0xFFFFFFFF:
            raise MediaTransportError("媒体URL主机名无效")
        packed = nums[0]
    elif len(nums) == 2:
        if nums[0] > 0xFF or nums[1] > 0xFFFFFF:
            raise MediaTransportError("媒体URL主机名无效")
        packed = (nums[0] << 24) | nums[1]
    elif len(nums) == 3:
        if nums[0] > 0xFF or nums[1] > 0xFF or nums[2] > 0xFFFF:
            raise MediaTransportError("媒体URL主机名无效")
        packed = (nums[0] << 24) | (nums[1] << 16) | nums[2]
    elif len(nums) == 4:
        if any(n > 0xFF for n in nums):
            raise MediaTransportError("媒体URL主机名无效")
        packed = (nums[0] << 24) | (nums[1] << 16) | (nums[2] << 8) | nums[3]
    else:
        raise MediaTransportError("媒体URL主机名无效")
    return ipaddress.IPv4Address(packed)


def _validate_public_ip(text: str | ipaddress.IPv4Address | ipaddress.IPv6Address) -> None:
    """Reject any loopback, private, link-local, CGNAT, multicast, reserved, or transition IP."""
    try:
        address = text if isinstance(text, (ipaddress.IPv4Address, ipaddress.IPv6Address)) else ipaddress.ip_address(text)
    except ValueError:
        raise MediaTransportError("媒体DNS返回无效地址") from None
    if address.version == 6 and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    if address.version == 6:
        if (
            address.is_site_local
            or address.sixtofour is not None
            or address.teredo is not None
            or address in _NAT64_WELL_KNOWN
            or address in _NAT64_LOCAL_USE
        ):
            raise MediaTransportError("媒体DNS指向非公网IPv6地址，已阻止连接")
    else:
        if address in _CGNAT_NET or address in _IPV4_BENCHMARK_NET:
            raise MediaTransportError("媒体DNS指向非公网地址，已阻止连接")
    if (
        not address.is_global
        or address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
    ):
        raise MediaTransportError("媒体DNS指向非公网地址，已阻止连接")


def _normalize_url(value: str) -> tuple[str, str, str, int, str]:
    """Validate and canonicalize an anonymous credential-free HTTP(S) URL."""
    if not isinstance(value, str) or not value or len(value) > 8192:
        raise MediaTransportError("媒体URL无效或过长")
    if any(ord(c) <= 32 or ord(c) == 127 for c in value) or "\\" in value:
        raise MediaTransportError("媒体URL含无效字符")
    try:
        parts = urlsplit(value)
        scheme = parts.scheme.lower()
        if scheme not in ("http", "https") or not parts.hostname:
            raise ValueError()
        if parts.username is not None or parts.password is not None or parts.fragment:
            raise ValueError()
        raw_host = parts.hostname
        if "%" in raw_host or raw_host.endswith(".") or len(raw_host) > 253:
            raise ValueError()
        host = raw_host.encode("idna").decode("ascii").lower()
        try:
            host = str(ipaddress.ip_address(host))
        except ValueError:
            if _OBFUSCATED_IPV4_RE.fullmatch(host):
                host = str(_parse_obfuscated_ipv4_literal(host))
            elif not all(c.isalnum() or c in "-." for c in host) or ":" in host:
                raise ValueError()
        port = parts.port if parts.port is not None else (443 if scheme == "https" else 80)
        if not 1 <= port <= 65535:
            raise ValueError()
        authority = f"[{host}]" if ":" in host else host
        if port != (443 if scheme == "https" else 80):
            authority += f":{port}"
        normalized = urlunsplit((scheme, authority, parts.path or "/", parts.query, ""))
        return normalized, scheme, host, port, f"{scheme}://{authority}"
    except MediaTransportError:
        raise
    except (ValueError, UnicodeError):
        raise MediaTransportError("仅允许无凭据的HTTP/HTTPS媒体URL") from None


def _referer_origin(value: str) -> str:
    if not value:
        return ""
    return _normalize_url(value)[4] + "/"


def _parse_proxy(value) -> dict | None:
    """Allow only an explicit numeric loopback HTTP core proxy; fail closed otherwise."""
    if value is None:
        return None
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 4096
        or any(ord(c) <= 32 or ord(c) == 127 for c in value)
        or "\\" in value
    ):
        raise MediaTransportError("代理端点无效")
    try:
        p = urlsplit(value)
        raw_host = p.hostname or ""
        authority = f"[{raw_host}]" if ":" in raw_host else raw_host
        if p.port is not None:
            authority += f":{p.port}"
        normalized, scheme, host, port, origin = _normalize_url(
            urlunsplit((p.scheme, authority, p.path, p.query, p.fragment))
        )
        authorization = None
        if p.username is not None:
            username = unquote(p.username, errors="strict")
            password = unquote(p.password or "", errors="strict")
            if (
                ":" in username
                or len(username) + len(password) > 1024
                or any(ord(c) < 32 or ord(c) == 127 for c in username + password)
            ):
                raise ValueError()
            authorization = "Basic " + base64.b64encode((username + ":" + password).encode("utf-8")).decode("ascii")
        address = ipaddress.ip_address(host)
    except (ValueError, UnicodeError, MediaTransportError):
        raise MediaTransportError("代理必须是用户明确选择的本机core数字地址") from None
    if scheme != "http" or not address.is_loopback or urlsplit(normalized).path != "/" or p.query:
        raise MediaTransportError("仅支持明确选择的本机HTTP core端点；不支持远端DNS代理")
    family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
    sockaddr = (host, port, 0, 0) if family == socket.AF_INET6 else (host, port)
    return {
        "url": origin,
        "host": host,
        "port": port,
        "family": family,
        "sockaddr": sockaddr,
        "authorization": authorization,
    }


def _resolve_public_addresses(
    host: str,
    port: int,
    *,
    cancel=None,
    deadline: float | None = None,
) -> tuple[tuple[int, int, int, tuple], ...]:
    """Resolve host once and validate every IP is strictly public (rejects mixed answers)."""
    if deadline is not None:
        _check_budget(cancel, deadline)
    elif _is_cancelled(cancel):
        raise MediaCancelled("媒体请求已取消")
    if not isinstance(host, str) or not host or len(host) > 253 or "%" in host:
        raise MediaTransportError("媒体URL主机名无效")
    canonical = host.rstrip(".").lower()
    if canonical == "localhost" or canonical.endswith(_BLOCKED_HOST_SUFFIXES):
        raise MediaTransportError("媒体DNS指向非公网地址，已阻止连接")
    try:
        literal = ipaddress.ip_address(canonical)
    except ValueError:
        literal = None
    if literal is not None:
        _validate_public_ip(literal)
        if literal.version == 6:
            return ((socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP, (str(literal), port, 0, 0)),)
        return ((socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, (str(literal), port)),)
    if _OBFUSCATED_IPV4_RE.fullmatch(canonical):
        literal_v4 = _parse_obfuscated_ipv4_literal(canonical)
        _validate_public_ip(literal_v4)
        return ((socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, (str(literal_v4), port)),)

    rows = _getaddrinfo_bounded(canonical, port, cancel=cancel, deadline=deadline)
    if not rows or len(rows) > 64:
        raise MediaTransportError("媒体DNS地址为空或过多")
    checked: list[tuple[int, int, int, tuple]] = []
    for family, kind, proto, _canonname, address in rows:
        if (
            family not in (socket.AF_INET, socket.AF_INET6)
            or kind != socket.SOCK_STREAM
            or proto != socket.IPPROTO_TCP
            or not isinstance(address, tuple)
            or len(address) < 2
            or address[1] != port
        ):
            raise MediaTransportError("媒体DNS地址类型或端口无效")
        if family == socket.AF_INET6 and (len(address) != 4 or address[2] or address[3]):
            raise MediaTransportError("不允许带作用域的IPv6地址")
        _validate_public_ip(address[0])
        row = (family, kind, proto, address)
        if row not in checked:
            checked.append(row)
    return tuple(checked)


def _getaddrinfo_bounded(host: str, port: int, *, cancel=None, deadline: float | None = None):
    """Run socket.getaddrinfo bounded by cancel and total deadline."""
    if cancel is None and deadline is None:
        try:
            return socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
        except OSError:
            raise MediaTransportError("媒体DNS解析失败") from None

    box: dict[str, object] = {}
    done = threading.Event()

    def _resolve_worker() -> None:
        try:
            box["rows"] = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
        except BaseException as exc:  # noqa: BLE001
            box["err"] = exc
        finally:
            done.set()

    worker = threading.Thread(target=_resolve_worker, name="COZONE-pooled-dns", daemon=True)
    worker.start()
    while not done.is_set():
        if _is_cancelled(cancel):
            raise MediaCancelled("媒体请求已取消")
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise MediaTransportError("媒体请求超过总时限")
            wait_s = min(0.025, remaining)
        else:
            wait_s = 0.025
        done.wait(timeout=wait_s)
    worker.join(timeout=0.05)
    if "err" in box:
        raise MediaTransportError("媒体DNS解析失败") from None
    return box.get("rows")


# ---------------------------------------------------------------------------
# Lazy requests/urllib3 stack (zero socket.* audit events at import time)
# ---------------------------------------------------------------------------

class _RejectAllCookiePolicy(http.cookiejar.DefaultCookiePolicy):
    def set_ok(self, cookie, request) -> bool:
        return False

    def return_ok(self, cookie, request) -> bool:
        return False


class _TrackedSSLSocket(ssl.SSLSocket):
    """SSLSocket registered with the active request tracker prior to TLS handshake."""

    def do_handshake(self, *args, **kwargs):
        tracker = getattr(_HOP_CTX, "tracker", None)
        if tracker is not None:
            if not tracker.register_socket(self):
                _abort_socket(self)
                raise OSError("Pooled HTTP request cancelled before TLS handshake")
            conn = getattr(_HOP_CTX, "conn", None)
            if conn is not None and hasattr(conn, "_remember_tracked_sock"):
                conn._remember_tracked_sock(self)
        return super().do_handshake(*args, **kwargs)


class _TrackedSSLContext(ssl.SSLContext):
    """Strict-verification thread-safe SSLContext using _TrackedSSLSocket."""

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


def _build_ssl_context() -> ssl.SSLContext:
    """Build a strict-TLS _TrackedSSLContext with certifi CA bundle (no env overrides)."""
    import requests
    from urllib3.util.ssl_ import create_urllib3_context

    base = create_urllib3_context()
    ctx = _TrackedSSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.minimum_version = base.minimum_version
    ctx.maximum_version = base.maximum_version
    ctx.options |= base.options
    ctx.verify_flags |= base.verify_flags
    if getattr(ctx, "post_handshake_auth", None) is not None:
        ctx.post_handshake_auth = bool(getattr(base, "post_handshake_auth", True))
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.check_hostname = True
    ctx.hostname_checks_common_name = getattr(base, "hostname_checks_common_name", False)
    ca_path = requests.certs.where()
    if ca_path:
        ctx.load_verify_locations(cafile=ca_path)
    return ctx


def _get_tracked_ssl_context() -> ssl.SSLContext:
    global _TRACKED_SSL_CTX
    ctx = _TRACKED_SSL_CTX
    if ctx is not None:
        return ctx
    with _SSL_CTX_LOCK:
        if _TRACKED_SSL_CTX is None:
            _TRACKED_SSL_CTX = _build_ssl_context()
        return _TRACKED_SSL_CTX


def _load_http_stack() -> dict[str, object]:
    """Lazily import requests/urllib3 and construct the pinned 64x64 adapter classes."""
    global _HTTP_STACK
    stack = _HTTP_STACK
    if stack is not None:
        return stack

    import requests
    from requests.adapters import HTTPAdapter
    from requests.cookies import RequestsCookieJar
    from urllib3.connection import HTTPConnection, HTTPSConnection
    from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
    from urllib3.exceptions import (
        ConnectTimeoutError,
        HTTPError as _Urllib3HTTPError,
        IncompleteRead as _Urllib3IncompleteRead,
        NewConnectionError,
        ProtocolError as _Urllib3ProtocolError,
    )
    from urllib3.util.connection import _DEFAULT_TIMEOUT, _set_socket_options

    class _ZeroCookieJar(RequestsCookieJar):
        """Cookie jar that permanently discards Set-Cookie and never emits Cookie headers."""

        def __init__(self) -> None:
            super().__init__(policy=_RejectAllCookiePolicy())

        def set_cookie(self, cookie, *args, **kwargs) -> None:
            return None

        def set(self, name, value, **kwargs) -> None:
            return None

        def extract_cookies(self, response, request) -> None:
            return None

        def add_cookie_header(self, request) -> None:
            return None

        def update(self, other) -> None:
            return None

    class _ZeroCookieSession(requests.Session):
        """Thread-safe anonymous requests.Session with zero cookie persistence and trust_env=False."""

        def __init__(self) -> None:
            super().__init__()
            self.trust_env = False
            self.cookies = _ZeroCookieJar()
            self.headers.clear()
            self.proxies = {}
            self.auth = None

        def prepare_request(self, request):
            prepared = super().prepare_request(request)
            for hdr in list(prepared.headers.keys()):
                if hdr.lower() == "cookie":
                    prepared.headers.pop(hdr, None)
            return prepared

    def _dial_numeric_addresses(
        conn,
        addresses: tuple[tuple[int, int, int, tuple], ...],
        timeout,
        source_address,
        socket_options,
    ) -> tuple[socket.socket, str]:
        """Connect TCP directly to pre-validated numeric sockaddr tuples (never resolves DNS)."""
        tracker: _RequestTracker | None = getattr(_HOP_CTX, "tracker", None)
        deadline: float | None = getattr(_HOP_CTX, "deadline", None)
        last_error: BaseException | None = None
        for family, kind, proto, sockaddr in addresses:
            if tracker is not None:
                if tracker.is_cancelled():
                    raise NewConnectionError(conn, "Request cancelled before connect")
                if tracker.is_timed_out():
                    raise ConnectTimeoutError(conn, "Request deadline exceeded before connect")
            attempt_timeout = timeout
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ConnectTimeoutError(conn, "Request deadline exceeded before connect")
                if attempt_timeout is _DEFAULT_TIMEOUT or attempt_timeout is None:
                    attempt_timeout = remaining
                else:
                    attempt_timeout = min(float(attempt_timeout), remaining)
            sock: socket.socket | None = None
            try:
                sock = socket.socket(family, kind, proto)
                _set_socket_options(sock, socket_options)
                if kind == socket.SOCK_STREAM:
                    try:
                        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    except OSError:
                        pass
                if attempt_timeout is not _DEFAULT_TIMEOUT and attempt_timeout is not None:
                    sock.settimeout(max(0.01, float(attempt_timeout)))
                if source_address:
                    sock.bind(source_address)
                if tracker is not None:
                    if not tracker.register_socket(sock):
                        sock.close()
                        raise NewConnectionError(conn, "Request cancelled before connect")
                    conn._remember_tracked_sock(sock, tracker)
                sock.connect(sockaddr)
                return sock, str(sockaddr[0])
            except socket.timeout as exc:
                last_error = exc
                if sock is not None:
                    if tracker is not None:
                        tracker.unregister_socket(sock)
                    try:
                        sock.close()
                    except OSError:
                        pass
                if tracker is not None and (tracker.is_cancelled() or tracker.is_timed_out()):
                    raise ConnectTimeoutError(conn, "Connection timed out") from exc
            except OSError as exc:
                last_error = exc
                if sock is not None:
                    if tracker is not None:
                        tracker.unregister_socket(sock)
                    try:
                        sock.close()
                    except OSError:
                        pass
                if tracker is not None and (tracker.is_cancelled() or tracker.is_timed_out()):
                    raise NewConnectionError(conn, "Connection aborted") from exc
            except BaseException:
                if sock is not None:
                    if tracker is not None:
                        tracker.unregister_socket(sock)
                    try:
                        sock.close()
                    except OSError:
                        pass
                raise
        if isinstance(last_error, socket.timeout):
            raise ConnectTimeoutError(conn, f"Connection to {conn.host} timed out") from last_error
        raise NewConnectionError(conn, f"Failed to establish pinned connection: {last_error}")

    class _TrackedPinnedMixin:
        """Mixin enforcing numeric IP pinning and active socket cancellation tracking."""

        _pinned_ip: str | None = None
        _pinned_proxy_ip: str | None = None

        def _remember_tracked_sock(self, sock: object | None, tracker: _RequestTracker | None = None) -> None:
            if sock is None:
                return
            tracked = getattr(self, "_tracked_socks", None)
            if tracked is None:
                tracked = []
                self._tracked_socks = tracked
            tracked.append((sock, tracker))

        def _track_current_sock(self) -> bool:
            sock = getattr(self, "sock", None)
            tracker: _RequestTracker | None = getattr(_HOP_CTX, "tracker", None)
            if sock is None or tracker is None:
                return True
            if not tracker.register_socket(sock):
                return False
            self._remember_tracked_sock(sock, tracker)
            return True

        def _untrack_all_socks(self) -> None:
            tracked = getattr(self, "_tracked_socks", None)
            if not tracked:
                return
            items = list(tracked)
            tracked.clear()
            for sock, tracker in items:
                if tracker is not None:
                    tracker.unregister_socket(sock)

        def _new_conn(self) -> socket.socket:
            hop_host = getattr(_HOP_CTX, "host", None)
            hop_port = getattr(_HOP_CTX, "port", None)
            addresses = getattr(_HOP_CTX, "addresses", None)
            normalized_self_host = str(self.host or "").strip("[]").lower()
            if addresses is None or hop_host != normalized_self_host or hop_port != self.port:
                deadline = getattr(_HOP_CTX, "deadline", None)
                tracker = getattr(_HOP_CTX, "tracker", None)
                cancel = tracker._cancel if tracker is not None else None
                try:
                    addresses = _resolve_public_addresses(
                        normalized_self_host, self.port, cancel=cancel, deadline=deadline
                    )
                except MediaTransportError as exc:
                    raise NewConnectionError(self, str(exc)) from exc
            sock, pinned_ip = _dial_numeric_addresses(
                self,
                addresses,
                self.timeout,
                self.source_address,
                self.socket_options,
            )
            self._pinned_ip = pinned_ip
            sys.audit("http.client.connect", self, self.host, self.port)
            return sock

        def connect(self) -> None:
            prev_conn = getattr(_HOP_CTX, "conn", None)
            _HOP_CTX.conn = self
            try:
                super().connect()
            except BaseException:
                self._untrack_all_socks()
                raise
            finally:
                _HOP_CTX.conn = prev_conn
            if not self._track_current_sock():
                self._untrack_all_socks()
                raise NewConnectionError(self, "Request cancelled during connect")

        def request(self, *args, **kwargs) -> None:
            if self.sock is not None and not self._track_current_sock():
                raise OSError("Request cancelled before sending request")
            super().request(*args, **kwargs)

        def getresponse(self):
            if self.sock is not None and not self._track_current_sock():
                raise OSError("Request cancelled before reading response")
            return super().getresponse()

        def close(self) -> None:
            try:
                super().close()
            finally:
                self._pinned_ip = None
                self._pinned_proxy_ip = None
                self._untrack_all_socks()

    class _PinnedHTTPConnection(_TrackedPinnedMixin, HTTPConnection):
        pass

    class _PinnedHTTPSConnection(_TrackedPinnedMixin, HTTPSConnection):
        pass

    class _PinnedProxiedConnectionMixin(_TrackedPinnedMixin):
        """Connect TCP exclusively to the validated numeric loopback HTTP core proxy."""

        def _new_conn(self) -> socket.socket:
            proxy_info = getattr(_HOP_CTX, "proxy_info", None)
            if proxy_info is None:
                raise NewConnectionError(self, "Missing validated loopback proxy context")
            proxy_addresses = (
                (proxy_info["family"], socket.SOCK_STREAM, socket.IPPROTO_TCP, proxy_info["sockaddr"]),
            )
            sock, proxy_ip = _dial_numeric_addresses(
                self,
                proxy_addresses,
                self.timeout,
                self.source_address,
                self.socket_options,
            )
            self._pinned_proxy_ip = proxy_ip
            sys.audit("http.client.connect", self, proxy_info["host"], proxy_info["port"])
            return sock

    class _PinnedProxiedHTTPConnection(_PinnedProxiedConnectionMixin, HTTPConnection):
        pass

    class _PinnedProxiedHTTPSConnection(_PinnedProxiedConnectionMixin, HTTPSConnection):
        pass

    class _PinnedPoolMixin:
        """Validate pinned IP affinity on reused keep-alive sockets and untrack on pool return."""

        def _get_conn(self, timeout=None):
            allowed_ips = getattr(_HOP_CTX, "allowed_ips", None)
            while True:
                conn = super()._get_conn(timeout=timeout)
                if getattr(conn, "sock", None) is None:
                    return conn
                pinned_ip = getattr(conn, "_pinned_ip", None)
                if allowed_ips is not None and pinned_ip in allowed_ips:
                    return conn
                conn.close()

        def _put_conn(self, conn) -> None:
            if conn is not None and hasattr(conn, "_untrack_all_socks"):
                conn._untrack_all_socks()
            super()._put_conn(conn)

    class _PinnedHTTPConnectionPool(_PinnedPoolMixin, HTTPConnectionPool):
        ConnectionCls = _PinnedHTTPConnection

    class _PinnedHTTPSConnectionPool(_PinnedPoolMixin, HTTPSConnectionPool):
        ConnectionCls = _PinnedHTTPSConnection

    class _PinnedProxiedHTTPConnectionPool(HTTPConnectionPool):
        ConnectionCls = _PinnedProxiedHTTPConnection

        def _get_conn(self, timeout=None):
            proxy_info = getattr(_HOP_CTX, "proxy_info", None)
            expected_ip = proxy_info["host"] if proxy_info is not None else None
            while True:
                conn = super()._get_conn(timeout=timeout)
                if getattr(conn, "sock", None) is None:
                    return conn
                if expected_ip is not None and getattr(conn, "_pinned_proxy_ip", None) == expected_ip:
                    return conn
                conn.close()

        def _put_conn(self, conn) -> None:
            if conn is not None and hasattr(conn, "_untrack_all_socks"):
                conn._untrack_all_socks()
            super()._put_conn(conn)

    class _PinnedProxiedHTTPSConnectionPool(_PinnedPoolMixin, HTTPSConnectionPool):
        ConnectionCls = _PinnedProxiedHTTPSConnection

        def _prepare_proxy(self, conn: HTTPSConnection) -> None:
            addresses = getattr(_HOP_CTX, "addresses", None)
            proxy_info = getattr(_HOP_CTX, "proxy_info", None)
            if not addresses or proxy_info is None:
                raise NewConnectionError(conn, "Missing pinned public target for HTTPS proxy tunnel")
            pinned_ip = str(addresses[0][3][0])
            tunnel_headers = dict(self.proxy_headers or {})
            if proxy_info.get("authorization"):
                tunnel_headers["Proxy-Authorization"] = proxy_info["authorization"]
            conn.server_hostname = self.host
            conn._pinned_ip = pinned_ip
            conn.set_tunnel(
                scheme="http",
                host=pinned_ip,
                port=self.port,
                headers=tunnel_headers,
            )
            conn.connect()

    class _PinnedHTTPAdapter(HTTPAdapter):
        """64x64 HTTPAdapter enforcing numeric IP pinning, SNI, and tracked sockets."""

        def __init__(self, *, pool_connections=POOL_CONNECTIONS, pool_maxsize=POOL_MAXSIZE, **kwargs) -> None:
            super().__init__(
                pool_connections=pool_connections,
                pool_maxsize=pool_maxsize,
                max_retries=0,
                **kwargs,
            )

        def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs) -> None:
            super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)
            self.poolmanager.pool_classes_by_scheme = {
                "http": _PinnedHTTPConnectionPool,
                "https": _PinnedHTTPSConnectionPool,
            }

        def proxy_manager_for(self, proxy, **proxy_kwargs):
            manager = super().proxy_manager_for(proxy, **proxy_kwargs)
            manager.pool_classes_by_scheme = {
                "http": _PinnedProxiedHTTPConnectionPool,
                "https": _PinnedProxiedHTTPSConnectionPool,
            }
            return manager

        def request_url(self, request, proxies):
            proxy_info = getattr(_HOP_CTX, "proxy_info", None)
            if proxy_info is not None and request.url:
                parts = urlsplit(request.url)
                if parts.scheme.lower() == "http":
                    addresses = getattr(_HOP_CTX, "addresses", None)
                    if not addresses:
                        raise ValueError("Missing pinned target IP for proxied HTTP request")
                    pinned_ip = str(addresses[0][3][0])
                    port = parts.port if parts.port is not None else 80
                    ip_authority = f"[{pinned_ip}]:{port}" if ":" in pinned_ip else f"{pinned_ip}:{port}"
                    return urlunsplit(("http", ip_authority, parts.path or "/", parts.query, ""))
            return super().request_url(request, proxies)

        def build_connection_pool_key_attributes(self, request, verify, cert=None):
            host_params, pool_kwargs = super().build_connection_pool_key_attributes(request, verify, cert=cert)
            if host_params.get("scheme") == "https" and verify is True and cert is None:
                pool_kwargs = dict(pool_kwargs)
                pool_kwargs["ssl_context"] = _get_tracked_ssl_context()
            return host_params, pool_kwargs

    created = {
        "session_cls": _ZeroCookieSession,
        "adapter_cls": _PinnedHTTPAdapter,
        "incomplete_errors": (_Urllib3IncompleteRead,),
        "transport_errors": (
            requests.RequestException,
            _Urllib3HTTPError,
            _Urllib3ProtocolError,
            ssl.SSLError,
            OSError,
            zlib.error,
        ),
    }
    with _HTTP_STACK_LOCK:
        if _HTTP_STACK is None:
            _HTTP_STACK = created
        return _HTTP_STACK


def _create_pooled_session():
    stack = _load_http_stack()
    session = stack["session_cls"]()
    adapter = stack["adapter_cls"](
        pool_connections=POOL_CONNECTIONS,
        pool_maxsize=POOL_MAXSIZE,
    )
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


def _get_session(proxy_key: str | None):
    global _DIRECT_SESSION
    if not proxy_key:
        with _SESSION_LOCK:
            if _DIRECT_SESSION is None:
                _DIRECT_SESSION = _create_pooled_session()
            return _DIRECT_SESSION
    evicted = []
    with _SESSION_LOCK:
        cached = _PROXY_SESSIONS.get(proxy_key)
        if cached is not None:
            _PROXY_SESSIONS.move_to_end(proxy_key)
            return cached
        created = _create_pooled_session()
        _PROXY_SESSIONS[proxy_key] = created
        while len(_PROXY_SESSIONS) > _MAX_CACHED_PROXY_SESSIONS:
            _old_key, old_sess = _PROXY_SESSIONS.popitem(last=False)
            evicted.append(old_sess)
    for old_sess in evicted:
        try:
            old_sess.close()
        except Exception:
            pass
    return created


def close_pooled_http() -> None:
    """Close and clear all cached 64x64 pooled sessions and reset internal state."""
    global _DIRECT_SESSION, _TRACKED_SSL_CTX
    sessions = []
    with _SESSION_LOCK:
        if _DIRECT_SESSION is not None:
            sessions.append(_DIRECT_SESSION)
            _DIRECT_SESSION = None
        sessions.extend(_PROXY_SESSIONS.values())
        _PROXY_SESSIONS.clear()
    with _SSL_CTX_LOCK:
        _TRACKED_SSL_CTX = None
    _CANCEL_MONITOR.stop()
    for sess in sessions:
        try:
            sess.close()
        except Exception:
            pass


atexit.register(close_pooled_http)


# ---------------------------------------------------------------------------
# Response header / body validation & streaming readers
# ---------------------------------------------------------------------------

def _header_list(raw_headers, name: str) -> list[str]:
    if raw_headers is None:
        return []
    getlist = getattr(raw_headers, "getlist", None)
    if callable(getlist):
        return list(getlist(name))
    get_all = getattr(raw_headers, "get_all", None)
    if callable(get_all):
        return list(get_all(name, []))
    val = raw_headers.get(name)
    return [val] if val is not None else []


def _safe_response_headers(raw_headers) -> dict[str, str]:
    if raw_headers is None:
        return {}
    result: dict[str, str] = {}
    for name in _SAFE_HEADERS:
        value = raw_headers.get(name)
        if value is not None:
            result[name] = str(value)[:8192]
    return result


def _validate_response_headers(raw_headers, max_bytes: int, *, check_size: bool = True) -> tuple[int | None, str]:
    lengths = _header_list(raw_headers, "Content-Length")
    if len(lengths) > 1 or (lengths and (not lengths[0].isascii() or not lengths[0].isdigit())):
        raise MediaTransportError("媒体Content-Length无效或重复")
    total = int(lengths[0]) if lengths else None
    if check_size and total is not None and total > max_bytes:
        raise MediaTransportError("媒体响应超过大小上限")
    transfers = _header_list(raw_headers, "Transfer-Encoding")
    if transfers and (len(transfers) != 1 or transfers[0].strip().lower() != "chunked" or lengths):
        raise MediaTransportError("媒体响应传输编码含歧义")
    encodings = _header_list(raw_headers, "Content-Encoding")
    encoding = (encodings[0] if encodings else "identity").strip().lower()
    if len(encodings) > 1 or encoding not in ("identity", "gzip", "deflate"):
        raise MediaTransportError("媒体响应压缩编码不受支持")
    return total, encoding


def _retry_delay(value: str | None) -> float | None:
    if not value:
        return None
    try:
        delay = float(value)
        if not math.isfinite(delay) or delay < 0:
            return None
        return delay
    except ValueError:
        try:
            return max(0.0, parsedate_to_datetime(value).timestamp() - time.time())
        except (ValueError, TypeError, OverflowError):
            return None


def _extract_raw_socket(raw) -> object | None:
    if raw is None:
        return None
    conn = getattr(raw, "_connection", None)
    if conn is not None:
        sock = getattr(conn, "sock", None)
        if sock is not None:
            return sock
    fp = getattr(raw, "_fp", None)
    if fp is not None:
        inner = getattr(fp, "fp", None)
        if inner is not None:
            raw_io = getattr(inner, "raw", None)
            sock = getattr(raw_io, "_sock", None)
            if sock is not None:
                return sock
            sock = getattr(inner, "_sock", None)
            if sock is not None:
                return sock
    return None


def _set_sock_timeout(sock: object | None, io_timeout: float, deadline: float) -> None:
    if sock is None:
        return
    setter = getattr(sock, "settimeout", None)
    if callable(setter):
        remaining = max(0.01, deadline - time.monotonic())
        try:
            setter(min(io_timeout, remaining))
        except OSError:
            pass


def _discard_response(resp) -> None:
    """Close an unread/aborted response and its socket without returning it to the pool."""
    if resp is None:
        return
    raw = getattr(resp, "raw", None)
    if raw is not None:
        try:
            raw.close()
        except Exception:
            pass
        try:
            raw._connection = None
        except Exception:
            pass
    try:
        resp._content_consumed = True
        resp.close()
    except Exception:
        pass


def _release_clean_response(resp) -> None:
    """Release a fully-read response's clean keep-alive socket back into the 64x64 pool."""
    raw = getattr(resp, "raw", None)
    if raw is not None:
        release = getattr(raw, "release_conn", None)
        if callable(release):
            try:
                release()
            except Exception:
                pass
    resp._content_consumed = True
    try:
        resp.close()
    except Exception:
        pass


def _read_binary_prefix(raw, max_bytes: int, io_timeout: float, cancel, deadline: float) -> bytes:
    """Read at most min(PREFIX_BYTES, max_bytes) raw bytes without waiting for the rest of the stream."""
    limit = min(PREFIX_BYTES, max_bytes)
    prefix = bytearray()
    sock = _extract_raw_socket(raw)
    if raw.chunked and raw.supports_chunked_reads():
        for chunk in raw.read_chunked(amt=limit, decode_content=False):
            _check_budget(cancel, deadline)
            _set_sock_timeout(sock, io_timeout, deadline)
            if not chunk:
                continue
            need = limit - len(prefix)
            prefix.extend(chunk[:need])
            if len(prefix) >= limit:
                break
        return bytes(prefix)

    while len(prefix) < limit:
        _check_budget(cancel, deadline)
        _set_sock_timeout(sock, io_timeout, deadline)
        chunk = raw.read1(limit - len(prefix), decode_content=False)
        if not chunk:
            break
        prefix.extend(chunk)
    return bytes(prefix)


def _read_text_body(
    raw,
    total: int | None,
    encoding: str,
    max_bytes: int,
    io_timeout: float,
    cancel,
    deadline: float,
) -> bytes:
    """Stream body to EOF while enforcing wire & decompressed max_bytes, io_timeout, and cancel."""
    decoder = (
        zlib.decompressobj(16 + zlib.MAX_WBITS if encoding == "gzip" else zlib.MAX_WBITS)
        if encoding != "identity"
        else None
    )
    output = bytearray()
    wire = 0
    sock = _extract_raw_socket(raw)

    def _consume(chunk: bytes) -> None:
        nonlocal wire
        wire += len(chunk)
        if wire > max_bytes:
            raise MediaTransportError("媒体元数据压缩前超过上限")
        left = max_bytes - len(output)
        try:
            decoded = decoder.decompress(chunk, left + 1) if decoder else chunk
        except zlib.error:
            raise MediaTransportError("媒体元数据压缩正文无效") from None
        if len(decoded) > left or (decoder and decoder.unconsumed_tail):
            raise MediaTransportError("媒体元数据解压后超过上限")
        output.extend(decoded)

    if raw.chunked and raw.supports_chunked_reads():
        _set_sock_timeout(sock, io_timeout, deadline)
        for chunk in raw.read_chunked(amt=min(_READ_CHUNK_BYTES, max_bytes + 1), decode_content=False):
            _check_budget(cancel, deadline)
            if chunk:
                _consume(chunk)
            _set_sock_timeout(sock, io_timeout, deadline)
    else:
        while True:
            _check_budget(cancel, deadline)
            _set_sock_timeout(sock, io_timeout, deadline)
            chunk = raw.read1(min(_READ_CHUNK_BYTES, max_bytes - wire + 1), decode_content=False)
            if not chunk:
                break
            _consume(chunk)

    if total is not None and wire != total:
        raise MediaTransportError("媒体元数据正文不完整")
    if decoder is not None:
        if not decoder.eof or decoder.unused_data:
            raise MediaTransportError("媒体元数据压缩正文不完整")
    _check_budget(cancel, deadline)
    return bytes(output)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def fetch_pooled_document(
    url,
    *,
    referer="",
    cancel=None,
    timeout=25,
    max_bytes=4194304,
    proxy=None,
    user_agent="",
    io_timeout=20.0,
    binary_prefix=False,
) -> MetadataResponse:
    """Fetch a public HTTP(S) document using the in-process 64x64 SSRF-pinned pool.

    Matches ``cozone.core.aggregation_http.fetch_document`` signature, return
    type (``MetadataResponse``), and exception classes (``MediaTransportError``
    / ``MediaCancelled``).
    """
    total_budget = _timeout(timeout)
    maximum = _size(max_bytes, MAX_METADATA_BYTES)
    idle = _timeout(io_timeout, 60)
    effective_ua = _user_agent(user_agent if user_agent != "" else f"COZONE/{__version__}")
    deadline = time.monotonic() + total_budget
    _check_budget(cancel, deadline)

    current, _, _, _, initial_origin = _normalize_url(url)
    origin_referer = _referer_origin(referer)
    proxy_info = _parse_proxy(proxy)
    stack = _load_http_stack()
    incomplete_errors = stack["incomplete_errors"]
    transport_errors = stack["transport_errors"]
    proxy_key: str | None = None
    if proxy_info is not None:
        auth_tag = hashlib.sha256((proxy_info["authorization"] or "").encode("ascii")).hexdigest()[:16]
        proxy_key = f"{proxy_info['url']}#{auth_tag}"
    session = _get_session(proxy_key)
    proxies_arg = {"http": proxy_info["url"], "https": proxy_info["url"]} if proxy_info is not None else {}

    tracker = _RequestTracker(cancel, deadline)
    _CANCEL_MONITOR.add(tracker)

    prev_host = getattr(_HOP_CTX, "host", None)
    prev_port = getattr(_HOP_CTX, "port", None)
    prev_addresses = getattr(_HOP_CTX, "addresses", None)
    prev_allowed_ips = getattr(_HOP_CTX, "allowed_ips", None)
    prev_deadline = getattr(_HOP_CTX, "deadline", None)
    prev_tracker = getattr(_HOP_CTX, "tracker", None)
    prev_proxy_info = getattr(_HOP_CTX, "proxy_info", None)

    redirects = 0
    retries = 0
    try:
        while True:
            _check_budget(cancel, deadline)
            current, scheme, host, port, origin = _normalize_url(current)
            addresses = _resolve_public_addresses(host, port, cancel=cancel, deadline=deadline)
            _check_budget(cancel, deadline)

            _HOP_CTX.host = host
            _HOP_CTX.port = port
            _HOP_CTX.addresses = addresses
            _HOP_CTX.allowed_ips = frozenset(str(row[3][0]) for row in addresses)
            _HOP_CTX.deadline = deadline
            _HOP_CTX.tracker = tracker
            _HOP_CTX.proxy_info = proxy_info

            headers = {
                "Host": origin.split("://", 1)[1],
                "User-Agent": effective_ua,
                "Accept": "*/*",
                "Accept-Encoding": "gzip, deflate",
                "Connection": "keep-alive",
            }
            if proxy_info is not None and scheme == "http" and proxy_info.get("authorization"):
                headers["Proxy-Authorization"] = proxy_info["authorization"]
            if origin_referer and origin == initial_origin:
                headers["Referer"] = origin_referer

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise MediaTransportError("媒体请求超过总时限")
            hop_timeout = min(idle, remaining)

            resp = None
            keep_alive_released = False
            try:
                resp = session.get(
                    current,
                    headers=headers,
                    timeout=(hop_timeout, hop_timeout),
                    stream=True,
                    allow_redirects=False,
                    verify=True,
                    proxies=proxies_arg,
                )
                raw = resp.raw
                raw_sock = _extract_raw_socket(raw)
                if raw_sock is not None and not tracker.register_socket(raw_sock):
                    _discard_response(resp)
                    resp = None
                    _check_budget(cancel, deadline)
                    raise MediaCancelled("媒体请求已取消")

                raw_headers = getattr(raw, "headers", None)
                status = int(resp.status_code)

                if status in (301, 302, 303, 307, 308):
                    locations = _header_list(raw_headers, "Location")
                    if len(locations) != 1 or redirects >= MAX_REDIRECTS:
                        raise MediaTransportError("媒体重定向无效或超过上限")
                    next_url, next_scheme, _, _, _ = _normalize_url(urljoin(current, locations[0]))
                    if scheme == "https" and next_scheme != "https":
                        raise MediaTransportError("拒绝媒体HTTPS降级重定向")
                    lengths = _header_list(raw_headers, "Content-Length")
                    if lengths == ["0"]:
                        raw.read1(1, decode_content=False)
                        _release_clean_response(resp)
                        keep_alive_released = True
                    else:
                        _discard_response(resp)
                    resp = None
                    current = next_url
                    redirects += 1
                    continue

                if status == 429:
                    retry_after = raw_headers.get("Retry-After") if raw_headers is not None else None
                    delay = _retry_delay(retry_after)
                    _discard_response(resp)
                    resp = None
                    if delay is None or delay > MAX_RETRY_AFTER or retries >= MAX_RATE_RETRIES or time.monotonic() + delay >= deadline:
                        raise MediaTransportError("媒体请求过于频繁（429），请稍后重试")
                    end = time.monotonic() + delay
                    while time.monotonic() < end:
                        _check_budget(cancel, deadline)
                        time.sleep(min(0.05, max(0.0, end - time.monotonic())))
                    retries += 1
                    continue

                if status != 200:
                    raise MediaTransportError(f"媒体返回HTTP {status}")

                content_type = str(raw_headers.get("Content-Type") or "")[:8192] if raw_headers is not None else ""
                safe_headers = _safe_response_headers(raw_headers)
                binary_metadata = _payload_mime(content_type)
                total, encoding = _validate_response_headers(
                    raw_headers,
                    maximum,
                    check_size=not binary_metadata,
                )

                if binary_metadata:
                    if binary_prefix:
                        body = _read_binary_prefix(raw, maximum, idle, cancel, deadline)
                    else:
                        body = b""
                    _discard_response(resp)
                    resp = None
                else:
                    body = _read_text_body(raw, total, encoding, maximum, idle, cancel, deadline)
                    _release_clean_response(resp)
                    keep_alive_released = True
                    resp = None

                return MetadataResponse(
                    url=current,
                    body=body,
                    content_type=content_type,
                    status=status,
                    headers=safe_headers,
                    body_truncated=binary_metadata,
                    total_bytes=total,
                )
            except MediaTransportError:
                raise
            except incomplete_errors:
                if tracker.is_cancelled():
                    raise MediaCancelled("媒体请求已取消") from None
                if tracker.is_timed_out():
                    raise MediaTransportError("媒体请求超过总时限") from None
                raise MediaTransportError("媒体元数据正文不完整") from None
            except transport_errors:
                if tracker.is_cancelled():
                    raise MediaCancelled("媒体请求已取消") from None
                if tracker.is_timed_out():
                    raise MediaTransportError("媒体请求超过总时限") from None
                raise MediaTransportError("媒体网络、TLS或响应读取失败") from None
            finally:
                if resp is not None and not keep_alive_released:
                    _discard_response(resp)
    finally:
        _CANCEL_MONITOR.remove(tracker)
        tracker.cleanup()
        _HOP_CTX.host = prev_host
        _HOP_CTX.port = prev_port
        _HOP_CTX.addresses = prev_addresses
        _HOP_CTX.allowed_ips = prev_allowed_ips
        _HOP_CTX.deadline = prev_deadline
        _HOP_CTX.tracker = prev_tracker
        _HOP_CTX.proxy_info = prev_proxy_info


__all__ = [
    "POOL_CONNECTIONS",
    "POOL_MAXSIZE",
    "MAX_REDIRECTS",
    "MAX_METADATA_BYTES",
    "PREFIX_BYTES",
    "MetadataResponse",
    "MediaTransportError",
    "MediaCancelled",
    "fetch_pooled_document",
    "close_pooled_http",
]
