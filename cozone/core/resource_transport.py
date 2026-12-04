"""Anonymous, bounded resource-search HTTP transport (no settings/bootstrap imports).

The public entry runs the blocking resolver/socket work in an owned disposable process.
Only that Popen is terminated on cancellation/deadline, and it is always reaped. DNS is
resolved and checked once per hop; connections use those numeric addresses, retaining
Host and TLS SNI/certificate verification for the original name. No global patches,
cookie jar, requests session, environment proxies or source authentication are involved.

An optional proxy is an explicitly selected local core HTTP endpoint, not a system
proxy. CONNECT/absolute-form targets are numeric checked IPs. We cannot attest to an
external core's implementation/remote DNS or routing; socks/remote-DNS modes are refused.
"""
from __future__ import annotations

import base64
import http.client
import ipaddress
import json
import math
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import threading
import time
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit
import zlib

from .resource_models import FetchResponse

MAX_WIRE_BYTES = 2 * 1024 * 1024
MAX_BODY_BYTES = 4 * 1024 * 1024
MAX_HEADER_BYTES = 32768
MAX_HEADER_LINE = 8192
MAX_REDIRECTS = 5
MAX_RATE_RETRIES = 1
MAX_RETRY_AFTER = 3.0
TOTAL_TIMEOUT = 25.0
IO_TIMEOUT = 3.0
MAX_WORKERS = 4
_PROCESS_SLOTS = threading.BoundedSemaphore(MAX_WORKERS)
_MAX_REPLY = 6 * 1024 * 1024
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


class ResourceFetchError(Exception):
    """A safe, user-facing transport failure."""


class ResourceCancelled(ResourceFetchError):
    pass


class ResourceRateLimited(ResourceFetchError):
    def __init__(self, message="资源库请求过于频繁（429），请稍后重试", retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after


def _check(stop, deadline):
    if stop is not None and (stop() if callable(stop) else stop.is_set()):
        raise ResourceCancelled("搜索请求已取消")
    if time.monotonic() >= deadline:
        raise ResourceFetchError("搜索请求超过总时限")


def _deadline(value):
    now = time.monotonic()
    if value is None:
        return now + TOTAL_TIMEOUT
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ResourceFetchError("搜索请求时限无效")
    return min(float(value), now + TOTAL_TIMEOUT)


def _url(value):
    if not isinstance(value, str) or not value or len(value) > 8192:
        raise ResourceFetchError("资源库URL无效或过长")
    if any(ord(c) <= 32 or ord(c) == 127 for c in value) or "\\" in value:
        raise ResourceFetchError("资源库URL含无效字符")
    try:
        parts = urlsplit(value)
        if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
            raise ValueError()
        if parts.username is not None or parts.password is not None or parts.fragment:
            raise ValueError()
        host = parts.hostname
        if "%" in host or host.endswith("."):
            raise ValueError()
        host = host.encode("idna").decode("ascii").lower()
        # Prevent non-canonical numeric host spellings from receiving special resolver treatment.
        try:
            host = str(ipaddress.ip_address(host))
        except ValueError:
            if not all(c.isalnum() or c in "-." for c in host) or ":" in host:
                raise ValueError()
        port = parts.port if parts.port is not None else (443 if parts.scheme.lower() == "https" else 80)
        if not 1 <= port <= 65535:
            raise ValueError()
        authority = f"[{host}]" if ":" in host else host
        if port != (443 if parts.scheme.lower() == "https" else 80):
            authority += f":{port}"
        normalized = urlunsplit((parts.scheme.lower(), authority, parts.path or "/", parts.query, ""))
        return normalized, parts.scheme.lower(), host, port, f"{parts.scheme.lower()}://{authority}"
    except (ValueError, UnicodeError):
        raise ResourceFetchError("仅允许无凭据的HTTP/HTTPS资源库URL") from None


def origin_of(url):
    """Canonical HTTP origin; exported for the controller's per-source allowlist."""
    return _url(url)[4]


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _same_site_host(allowed_host: str, candidate_host: str) -> bool:
    if candidate_host == allowed_host:
        return True
    if _is_ip(allowed_host) or _is_ip(candidate_host):
        return False
    a_bare = allowed_host[4:] if allowed_host.startswith("www.") else allowed_host
    c_bare = candidate_host[4:] if candidate_host.startswith("www.") else candidate_host
    if "." not in a_bare or "." not in c_bare:
        return False
    return a_bare == c_bare and {allowed_host, candidate_host} == {a_bare, "www." + a_bare}


def _origin_matches(candidate_origin: str, allowed_origin: str) -> bool:
    if candidate_origin == allowed_origin:
        return True
    _, c_scheme, c_host, c_port, _ = _url(candidate_origin)
    _, a_scheme, a_host, a_port, _ = _url(allowed_origin)
    if a_scheme == "https" and c_scheme != "https":
        return False
    if a_scheme == "http" and c_scheme == "https":
        if not (a_port == 80 and c_port == 443):
            return False
    elif c_scheme != a_scheme or c_port != a_port:
        return False
    return _same_site_host(a_host, c_host)


def origin_allowed(origin_or_url: str, allowed_origins) -> bool:
    """True when origin_or_url matches allowed_origins directly or via safe same-site
    http->https upgrade and/or bare<->www. host canonicalization (never HTTPS->HTTP)."""
    try:
        candidate = origin_of(origin_or_url)
    except ResourceFetchError:
        return False
    for allowed in allowed_origins:
        try:
            canonical = origin_of(allowed)
        except ResourceFetchError:
            continue
        if _origin_matches(candidate, canonical):
            return True
    return False


def _origins(origins, initial):
    if not isinstance(origins, (tuple, list)) or len(origins) > 64:
        raise ResourceFetchError("资源库origin白名单无效")
    result = set()
    for item in origins:
        parsed = _url(item)
        p = urlsplit(parsed[0])
        if p.path != "/" or p.query:
            raise ResourceFetchError("白名单必须是origin，不能是页面URL")
        result.add(parsed[4])
    if not result:
        result.add(initial)
    if not origin_allowed(initial, result):
        raise ResourceFetchError("资源库URL不在origin白名单内")
    return result


def _public_address(text, allow_loopback=False):
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        raise ResourceFetchError("DNS返回无效地址") from None
    if address.version == 6 and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    if address.version == 6:
        # Python 3.12 considers deprecated fec0::/10 site-local addresses global.
        # They still route inside a site and must never pass this public-only policy.
        if address.is_site_local:
            raise ResourceFetchError("资源库DNS指向站点本地IPv6地址，已阻止连接")
        if address.sixtofour is not None or address.teredo is not None or address in ipaddress.ip_network("64:ff9b::/96"):
            raise ResourceFetchError("不允许IPv6转换地址")
    if allow_loopback and address.is_loopback:
        return
    if not address.is_global or address.is_multicast or address.is_reserved:
        raise ResourceFetchError("资源库DNS指向非公网地址，已阻止连接")


def _resolve(host, port, allow_loopback):
    try:
        rows = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    except OSError:
        raise ResourceFetchError("资源库DNS解析失败") from None
    if not rows or len(rows) > 64:
        raise ResourceFetchError("资源库DNS地址为空或过多")
    checked = []
    for family, kind, proto, _, address in rows:
        if family not in (socket.AF_INET, socket.AF_INET6) or kind != socket.SOCK_STREAM or proto != socket.IPPROTO_TCP or address[1] != port:
            raise ResourceFetchError("DNS地址类型或端口无效")
        _public_address(address[0], allow_loopback)
        if family == socket.AF_INET6 and (address[2] or address[3]):
            raise ResourceFetchError("不允许带作用域的IPv6地址")
        row = (family, kind, proto, address)
        if row not in checked:
            checked.append(row)
    return checked


def _proxy(value):
    if value is None:
        return None
    # Core authentication is allowed ONLY on the explicit numeric loopback endpoint.
    # It never goes in source URLs, redirected requests, argv, error text or origin headers.
    if not isinstance(value, str) or len(value) > 4096 or any(ord(c) <= 32 or ord(c) == 127 for c in value) or "\\" in value:
        raise ResourceFetchError("代理端点无效")
    try:
        p = urlsplit(value)
        host = p.hostname or ""
        authority = f"[{host}]" if ":" in host else host
        if p.port is not None:
            authority += f":{p.port}"
        normalized, scheme, host, port, _ = _url(urlunsplit((p.scheme, authority, p.path, p.query, p.fragment)))
        authorization = None
        if p.username is not None:
            username = unquote(p.username, errors="strict")
            password = unquote(p.password or "", errors="strict")
            if ":" in username or len(username) + len(password) > 1024 or any(ord(c) < 32 or ord(c) == 127 for c in username + password):
                raise ValueError()
            authorization = "Basic " + base64.b64encode((username + ":" + password).encode("utf-8")).decode("ascii")
        address = ipaddress.ip_address(host)
    except (ValueError, UnicodeError):
        raise ResourceFetchError("代理必须是用户明确选择的本机core数字地址") from None
    if scheme != "http" or not address.is_loopback or urlsplit(normalized).path != "/" or p.query:
        raise ResourceFetchError("仅支持明确选择的本机HTTP core端点；不支持远端DNS代理")
    family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
    return {"addresses": [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP,
                           (host, port, 0, 0) if family == socket.AF_INET6 else (host, port))],
            "authorization": authorization}


class _HeaderReader:
    def __init__(self, fp):
        self.fp, self.used, self.active = fp, 0, True
        self.body_used = 0

    def _account(self, data):
        self.body_used += len(data)
        if self.body_used > MAX_WIRE_BYTES:
            raise ResourceFetchError("资源库响应含分块/尾部超过传输上限")
        return data

    def read(self, size=-1):
        if self.active:
            return self.fp.read(size)
        return self._account(self.fp.read(min(size if size >= 0 else MAX_WIRE_BYTES + 1,
                                             MAX_WIRE_BYTES - self.body_used + 1)))

    def read1(self, size=-1):
        if self.active:
            return self.fp.read1(size)
        return self._account(self.fp.read1(min(size if size >= 0 else MAX_WIRE_BYTES + 1,
                                              MAX_WIRE_BYTES - self.body_used + 1)))

    def readline(self, limit=-1):
        if not self.active:
            return self._account(self.fp.readline(min(limit if limit >= 0 else MAX_HEADER_LINE + 1,
                                                     MAX_HEADER_LINE + 1)))
        line = self.fp.readline(min(limit if limit >= 0 else MAX_HEADER_LINE + 1, MAX_HEADER_LINE + 1))
        self.used += len(line)
        if len(line) > MAX_HEADER_LINE or self.used > MAX_HEADER_BYTES:
            raise ResourceFetchError("资源库响应头超过上限")
        return line

    def __getattr__(self, name):
        return getattr(self.fp, name)


class _Response(http.client.HTTPResponse):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fp = _HeaderReader(self.fp)

    def begin(self):
        reader = self.fp
        super().begin()
        reader.active = False


class _PinnedConnection(http.client.HTTPConnection):
    response_class = _Response

    def __init__(self, host, port, addresses, scheme, deadline, stop, proxy=None):
        super().__init__(host, port, timeout=IO_TIMEOUT)
        self.addresses, self.scheme = addresses, scheme
        self.deadline, self.stop, self.proxy = deadline, stop, proxy
        self.selected_ip = None

    def connect(self):
        _check(self.stop, self.deadline)
        # Each checked target gets a fresh tunnel. A reachable local core is not
        # proof that its first IPv6/IPv4 destination is reachable from its exit.
        targets = self.addresses if self.proxy else (None,)
        for destination in targets:
            endpoints = self.proxy["addresses"] if self.proxy else self.addresses
            for family, kind, proto, address in endpoints:
                _check(self.stop, self.deadline)
                sock = None
                try:
                    if self.proxy and self.scheme == "https":
                        tunnel_headers = {"Proxy-Authorization": self.proxy["authorization"]} if self.proxy["authorization"] else {}
                        self.set_tunnel(destination[3][0], self.port, headers=tunnel_headers)
                    sock = socket.socket(family, kind, proto)
                    sock.settimeout(min(IO_TIMEOUT, max(.01, self.deadline - time.monotonic())))
                    sock.connect(address)  # never resolve a hostname a second time
                    self.sock = sock
                    self.selected_ip = destination[3][0] if self.proxy else address[0]
                    if self.proxy and self.scheme == "https":
                        self._tunnel()
                    if self.scheme == "https":
                        self.sock = ssl.create_default_context().wrap_socket(self.sock, server_hostname=self.host)
                    return
                except (OSError, http.client.HTTPException):
                    self.close()
                    if sock is not None:
                        sock.close()
        raise ResourceFetchError("无法连接资源库或所选代理")


def _retry_delay(value):
    if not value:
        return None
    try:
        delay = float(value)
        if not math.isfinite(delay) or delay < 0:
            return None
        return delay
    except ValueError:
        from email.utils import parsedate_to_datetime
        try:
            return max(0., parsedate_to_datetime(value).timestamp() - time.time())
        except (ValueError, TypeError, OverflowError):
            return None


def _brotli_module():
    for name in ("brotli", "brotlicffi"):
        try:
            return __import__(name)
        except ImportError:
            continue
    return None


def _accept_encoding() -> str:
    return "gzip, deflate, br" if _brotli_module() is not None else "gzip, deflate"


class _BrotliDecoder:
    def __init__(self, mod):
        self._dec = mod.Decompressor()
        self._error = getattr(mod, "error", Exception)
        self.unconsumed_tail = b""
        self.unused_data = b""

    def decompress(self, chunk: bytes, max_length: int) -> bytes:
        try:
            if hasattr(self._dec, "process"):
                try:
                    out = self._dec.process(chunk, output_buffer_limit=max_length)
                except TypeError:
                    out = self._dec.process(chunk)
                can_more = getattr(self._dec, "can_accept_more_data", None)
                if callable(can_more) and not can_more():
                    self.unconsumed_tail = b"1"
            else:
                try:
                    out = self._dec.decompress(chunk, max_length=max_length)
                except TypeError:
                    out = self._dec.decompress(chunk)
        except self._error:
            raise ResourceFetchError("资源库压缩正文无效或损坏") from None
        return out

    @property
    def eof(self) -> bool:
        is_finished = getattr(self._dec, "is_finished", None)
        return bool(is_finished()) if callable(is_finished) else True


def _body(response, conn, stop, deadline, used):
    lengths = response.headers.get_all("Content-Length", [])
    if len(lengths) > 1 or (lengths and (not lengths[0].isascii() or not lengths[0].isdigit())):
        raise ResourceFetchError("响应Content-Length无效或重复")
    if lengths and int(lengths[0]) > MAX_WIRE_BYTES - used[0]:
        raise ResourceFetchError("资源库响应超过压缩前上限")
    transfers = response.headers.get_all("Transfer-Encoding", [])
    if transfers and (len(transfers) != 1 or transfers[0].lower() != "chunked" or lengths):
        raise ResourceFetchError("响应传输编码无效或含歧义")
    encodings = response.headers.get_all("Content-Encoding", [])
    encoding = (encodings[0] if encodings else "identity").strip().lower()
    if len(encodings) > 1 or encoding not in ("identity", "gzip", "deflate", "br"):
        raise ResourceFetchError("资源库响应压缩编码不受支持")
    if encoding == "br":
        br_mod = _brotli_module()
        if br_mod is None:
            raise ResourceFetchError("资源库响应压缩编码不受支持")
        decoder = _BrotliDecoder(br_mod)
    elif encoding != "identity":
        decoder = zlib.decompressobj(16 + zlib.MAX_WBITS if encoding == "gzip" else zlib.MAX_WBITS)
    else:
        decoder = None
    output = bytearray()
    wire = 0
    while True:
        _check(stop, deadline)
        if conn.sock:
            conn.sock.settimeout(min(IO_TIMEOUT, max(.01, deadline - time.monotonic())))
        chunk = response.read1(min(16384, MAX_WIRE_BYTES - used[0] + 1))
        if not chunk:
            break
        wire += len(chunk)
        used[0] += len(chunk)
        if used[0] > MAX_WIRE_BYTES:
            raise ResourceFetchError("资源库响应超过压缩前上限")
        remaining = MAX_BODY_BYTES - used[1]
        decoded = decoder.decompress(chunk, remaining + 1) if decoder else chunk
        if len(decoded) > remaining or (decoder and decoder.unconsumed_tail):
            raise ResourceFetchError("资源库响应超过解压后上限")
        used[1] += len(decoded)
        output.extend(decoded)
    if lengths and wire != int(lengths[0]):
        raise ResourceFetchError("资源库响应正文不完整")
    if decoder and (not decoder.eof or decoder.unused_data):
        raise ResourceFetchError("资源库压缩正文不完整或含多余数据")
    _check(stop, deadline)
    return bytes(output)


def _fetch_in_process(url, *, stop=None, deadline=None, proxy_url=None, allowed_origins=(), allow_loopback=False):
    """Worker-only synchronous implementation; tests may inject DNS/socket fakes here."""
    deadline = _deadline(deadline)
    current, _, _, _, origin = _url(url)
    allowed = _origins(allowed_origins, origin)
    proxy = _proxy(proxy_url)
    used = [0, 0]
    redirects = retries = 0
    while True:
        _check(stop, deadline)
        current, scheme, host, port, origin = _url(current)
        if not origin_allowed(origin, allowed):
            raise ResourceFetchError("重定向不在资源库origin白名单内")
        addresses = _resolve(host, port, allow_loopback)
        _check(stop, deadline)
        conn = _PinnedConnection(host, port, addresses, scheme, deadline, stop, proxy)
        response = None
        try:
            conn.connect()
            path = urlsplit(current)
            target = urlunsplit(("", "", path.path, path.query, ""))
            if proxy and scheme == "http":
                ip = f"[{conn.selected_ip}]" if ":" in conn.selected_ip else conn.selected_ip
                target = urlunsplit((scheme, f"{ip}:{port}", path.path, path.query, ""))
            request_headers = {
                "Host": origin.split("://", 1)[1], "User-Agent": DEFAULT_USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/json,text/plain;q=0.8",
                "Accept-Encoding": _accept_encoding(),
                "Connection": "close",
            }
            if proxy and scheme == "http" and proxy["authorization"]:
                request_headers["Proxy-Authorization"] = proxy["authorization"]
            conn.request("GET", target, headers=request_headers)
            response = conn.getresponse()
            headers = {k.lower(): v for k, v in response.getheaders()}
            if response.status in (301, 302, 303, 307, 308):
                locations = response.headers.get_all("Location", [])
                if len(locations) != 1 or redirects >= MAX_REDIRECTS:
                    raise ResourceFetchError("资源库重定向无效或超过上限")
                redirected = _url(urljoin(current, locations[0]))
                if scheme == "https" and redirected[1] != "https":
                    raise ResourceFetchError("拒绝HTTPS降级重定向")
                if not origin_allowed(redirected[4], allowed):
                    raise ResourceFetchError("重定向不在资源库origin白名单内")
                current = redirected[0]
                redirects += 1
                continue
            if response.status == 429:
                delay = _retry_delay(headers.get("retry-after"))
                if delay is None or delay > MAX_RETRY_AFTER or retries >= MAX_RATE_RETRIES or time.monotonic() + delay >= deadline:
                    raise ResourceRateLimited(retry_after=delay)
                response.close()
                conn.close()
                until = time.monotonic() + delay
                while time.monotonic() < until:
                    _check(stop, deadline)
                    time.sleep(min(.05, max(0., until - time.monotonic())))
                retries += 1
                continue
            if not 200 <= response.status < 300:
                raise ResourceFetchError(f"资源库返回HTTP {response.status}")
            body = _body(response, conn, stop, deadline, used)
            return FetchResponse(current, response.status, body, headers)
        except ResourceFetchError:
            raise
        except (OSError, http.client.HTTPException, zlib.error, ValueError, OverflowError):
            raise ResourceFetchError("资源库连接、TLS或响应读取失败") from None
        finally:
            if response:
                response.close()
            conn.close()


def _worker_command():
    if getattr(sys, "frozen", False):
        return [sys.executable, "--resource-fetch"]
    return [sys.executable, "-m", "cozone.core.resource_fetch_worker"]


def fetch(url, *, stop=None, deadline=None, proxy_url=None, allowed_origins=(), allow_loopback=False):
    """Return FetchResponse. deadline is an absolute time.monotonic() timestamp.

    Empty origins pin to the initial URL origin. allow_loopback is an explicit fixture
    capability and permits loopback only, never private LAN/link-local addresses.
    No process is detached/abandoned; the capacity permit lasts through wait/reap.
    """
    deadline = _deadline(deadline)
    _check(stop, deadline)
    normalized = _url(url)
    origins = tuple(sorted(_origins(allowed_origins, normalized[4])))
    _proxy(proxy_url)
    if type(allow_loopback) is not bool:
        raise ResourceFetchError("loopback选项无效")
    if not _PROCESS_SLOTS.acquire(blocking=False):
        raise ResourceFetchError("搜索后台物理请求槽已满，请稍后重试")
    process = None
    try:
        request = json.dumps({"url": normalized[0], "timeout": max(.001, deadline - time.monotonic()),
                              "proxy_url": proxy_url, "allowed_origins": origins,
                              "allow_loopback": allow_loopback}, ensure_ascii=True).encode("ascii")
        # The trusted source root is the module lookup directory; never a downloaded artifact directory.
        root = str(Path(__file__).resolve().parents[2])
        kwargs = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
        process = subprocess.Popen(_worker_command(), cwd=root, stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **kwargs)
        pending = request
        while True:
            _check(stop, deadline)
            try:
                stdout, _ = process.communicate(input=pending, timeout=min(.05, max(.001, deadline - time.monotonic())))
                break
            except subprocess.TimeoutExpired:
                pending = None
        _check(stop, deadline)
        if process.returncode != 0 or len(stdout) > _MAX_REPLY:
            raise ResourceFetchError("资源库后台进程失败或响应超过上限")
        result = json.loads(stdout)
        if not result.get("ok"):
            kind = result.get("kind")
            if kind == "ResourceRateLimited":
                raise ResourceRateLimited(retry_after=result.get("retry_after"))
            if kind == "ResourceCancelled":
                raise ResourceCancelled("搜索请求已取消")
            raise ResourceFetchError(str(result.get("error", "资源库后台请求失败"))[:300])
        body = base64.b64decode(result["body"], validate=True)
        if len(body) > MAX_BODY_BYTES:
            raise ResourceFetchError("资源库响应超过上限")
        if not origin_allowed(result["url"], origins) or (normalized[1] == "https" and _url(result["url"])[1] != "https"):
            raise ResourceFetchError("后台响应origin不在白名单内")
        return FetchResponse(result["url"], int(result["status"]), body, result["headers"])
    except ResourceFetchError:
        raise
    except (OSError, ValueError, KeyError, TypeError):
        raise ResourceFetchError("资源库后台进程无法启动或返回无效响应") from None
    finally:
        try:
            if process is not None:
                if process.poll() is None:
                    try:
                        process.kill()  # exclusively the Popen handle we created, no PID/name scans
                    except ProcessLookupError:
                        pass
                process.wait()
                for stream in (process.stdin, process.stdout, process.stderr):
                    if stream is not None:
                        stream.close()
                handle = getattr(process, "_handle", None)
                if handle is not None and not getattr(handle, "closed", False):
                    handle.Close()
        finally:
            _PROCESS_SLOTS.release()


__all__ = ["fetch", "origin_of", "origin_allowed", "ResourceFetchError", "ResourceCancelled", "ResourceRateLimited"]
