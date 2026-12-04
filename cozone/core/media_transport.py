"""Bounded anonymous HTTP media transport in disposable, owned processes.

Public-IP resolution, numeric dialing, TLS/SNI and bounded HTTP headers reuse the
resource-search transport. Ordinary media never loads settings, cookies, visitor
sessions or environment proxies. A fixed internal public-catalogue policy can
carry only its own RAM visitor state, never account/browser cookies. Captured media has its own policy;
it does not pretend the parent SDK's SitesNetworkGuard protects this child.
"""

from __future__ import annotations

import base64
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import errno as _errno
import hashlib
import io
import json
import math
import os
from pathlib import Path
import queue
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urljoin, urlsplit, urlunsplit
import zlib

from . import resource_transport as _http

CHUNK_BYTES = 65536
PREFIX_BYTES = 4096
MAX_METADATA_BYTES = 4 * 1024 * 1024
MAX_DOWNLOAD_BYTES = 64 * 1024 * 1024 * 1024
MAX_PROTOCOL_LINE = 6 * 1024 * 1024
MAX_REQUEST_BYTES = 65536
MAX_WORKERS = 4
MAX_USER_AGENT_BYTES = 512
_SLOTS = threading.BoundedSemaphore(MAX_WORKERS)
_CONTAINMENT_FAULT = threading.Event()
_RETAINED_CLEANUPS = []
_FIXTURE_SCOPE = ContextVar("cozone_media_fixture_scope", default=None)
_PROFILE_KEYS = ("APPDATA", "LOCALAPPDATA", "USERPROFILE", "TEMP", "TMP", "HOME")
_SCOPE_MARKER = ".cozone-resource-selfcheck"
_SCOPE_MARKER_VALUE = "cozone-resource-selfcheck-v2"
_SAFE_HEADERS = ("content-type", "content-length", "etag", "last-modified", "accept-ranges", "content-range")
_PLAYLIST_MIMES = frozenset({
    "audio/mpegurl", "audio/x-mpegurl", "audio/vnd.apple.mpegurl", "audio/m3u", "audio/x-m3u", "audio/m3u8", "audio/x-m3u8",
    "video/vnd.apple.mpegurl",
    "application/mpegurl", "application/x-mpegurl", "application/vnd.apple.mpegurl",
    "application/m3u", "application/m3u8",
})
_BINARY_MEDIA_MIMES = frozenset({
    "application/mp4", "application/webm", "application/ogg", "application/octet-stream",
    "binary/octet-stream", "application/pdf", "application/epub+zip",
})


class MediaTransportError(RuntimeError):
    """A bounded anonymous transport failed; its text never includes raw URLs."""


class MediaCancelled(MediaTransportError):
    pass


class MediaLocalError(MediaTransportError):
    """An error at a known local file operation, not at a network read."""

    def __init__(self, message="", *, local="root", operation="", errno=None, winerror=None):
        if local not in ("disk", "root"):
            raise ValueError("媒体本机错误类型无效")
        super().__init__(message or ("媒体磁盘空间不足" if local == "disk" else "媒体下载目录不可用"))
        self.local, self.operation = local, str(operation)[:32]
        self.errno, self.winerror = errno, winerror


class MediaCleanupError(MediaTransportError):
    """Actual process/pipe/handle cleanup is unconfirmed; ownership is retained."""

    cleanup_uncertain = True

    def __init__(self, message="媒体后台清理未确认，已停止新的请求", *, ownership=None):
        super().__init__(message)
        self.ownership = ownership if ownership is not None else {}


def _raise_if_faulted():
    if _CONTAINMENT_FAULT.is_set():
        retained = dict(_RETAINED_CLEANUPS[-1].ownership) if _RETAINED_CLEANUPS else {}
        raise MediaCleanupError(ownership=retained)


def _scope_root(value, environment):
    supplied = Path(value)
    root = supplied.resolve(strict=True)
    if (
        not supplied.is_absolute()
        or root != supplied.absolute()
        or not root.is_dir()
        or re.fullmatch(r"og-v027-selfcheck-[0-9a-f]{32}", root.name) is None
    ):
        raise MediaTransportError("媒体测试scope路径无效")
    marker = root / _SCOPE_MARKER
    if (
        marker.is_symlink()
        or not marker.is_file()
        or marker.stat().st_size > 80
        or marker.read_text("utf-8") != _SCOPE_MARKER_VALUE
    ):
        raise MediaTransportError("媒体测试scope标记无效")
    for key in _PROFILE_KEYS:
        target = root / key
        actual = environment.get(key, "")
        if (
            not actual
            or not target.is_dir()
            or target.is_symlink()
            or target.resolve(strict=True) != target
            or Path(actual).resolve(strict=True) != target
        ):
            raise MediaTransportError("媒体测试scope六环境未隔离")
    return root


def _fixture_origins(values):
    if not isinstance(values, (tuple, list)) or len(values) > 16:
        raise MediaTransportError("媒体测试scope origin无效")
    result = set()
    for value in values:
        normalized, _scheme, _host, _port, origin = _http._url(value)
        parts = urlsplit(normalized)
        if parts.path != "/" or parts.query:
            raise MediaTransportError("媒体测试scope要求origin而不是页面")
        result.add(origin)
    return tuple(sorted(result))


@contextmanager
def _fixture_loopback_scope(sandbox, *, only_origins=()):
    """Private selfcheck capability; not a page/DTO option or environment toggle.

    The outer resource selfcheck validates freshness once. Later requests may
    legitimately create fixture/profile files; path, marker and six-environment
    identity remain required. This is containment, not a same-user security wall.
    """
    root = _scope_root(sandbox, os.environ)
    scope = (root, _fixture_origins(only_origins))
    token = _FIXTURE_SCOPE.set(scope)
    try:
        yield
    finally:
        _FIXTURE_SCOPE.reset(token)


_owned_loopback_fixture = _fixture_loopback_scope


class _FixtureLease:
    def __init__(self, scope):
        self.owned = scope is None
        self.root = self.cap = None
        self.parent = None
        if scope is None:
            self.parent = Path(tempfile.gettempdir()).resolve(strict=True)
            self.root = self.parent / ("og-v027-selfcheck-" + secrets.token_hex(16))
            self.root.mkdir()
            for key in _PROFILE_KEYS:
                (self.root / key).mkdir()
            (self.root / _SCOPE_MARKER).write_text(_SCOPE_MARKER_VALUE, encoding="utf-8")
            self.origins = ()
        else:
            self.root, self.origins = scope
            _scope_root(self.root, os.environ)
        self.environment = {key: str(self.root / key) for key in _PROFILE_KEYS}
        _scope_root(self.root, self.environment)
        nonce = secrets.token_hex(16)
        self.proof = {"sandbox": str(self.root), "parent_pid": os.getpid(), "nonce": nonce}
        self.cap = self.root / (".cozone-media-" + nonce + ".json")
        self.record = {
            "schema": "cozone.media-test-scope.v1",
            "parent_pid": os.getpid(),
            "nonce": nonce,
            "only_origins": self.origins,
        }
        with self.cap.open("x", encoding="ascii"):
            pass  # reserved exclusively; bound to the actual Popen before stdin

    def bind(self, process):
        self.record.update(spawn_pid=process.pid, launcher=str(Path(sys.executable).resolve()))
        with self.cap.open("w", encoding="ascii") as stream:
            json.dump(self.record, stream, ensure_ascii=True)

    def release(self):
        # Do not recurse through arbitrary paths. Every removed directory was
        # freshly created by this lease and must still be its exact empty path.
        _scope_root(self.root, self.environment)
        if self.cap is not None and self.cap.exists():
            if self.cap.is_symlink():
                raise MediaTransportError("媒体测试nonce清理身份未确认")
            self.cap.unlink()
        if self.owned:
            if self.root.parent != self.parent:
                raise MediaTransportError("媒体测试scope清理路径未确认")
            for key in _PROFILE_KEYS:
                (self.root / key).rmdir()
            (self.root / _SCOPE_MARKER).unlink()
            self.root.rmdir()


def _consume_fixture_scope(request):
    if not request["allow_loopback"]:
        if request.get("fixture_scope") is not None:
            raise MediaTransportError("普通媒体请求不能携带测试scope")
        return
    proof = request.get("fixture_scope")
    if not isinstance(proof, dict) or set(proof) != {"sandbox", "parent_pid", "nonce"}:
        raise MediaTransportError("媒体loopback需要有效的隔离测试scope")
    if (
        type(proof["parent_pid"]) is not int
        or proof["parent_pid"] <= 0
        or not isinstance(proof["nonce"], str)
        or re.fullmatch(r"[0-9a-f]{32}", proof["nonce"]) is None
    ):
        raise MediaTransportError("媒体测试scope父进程或nonce无效")
    root = _scope_root(proof["sandbox"], os.environ)
    cap = root / (".cozone-media-" + proof["nonce"] + ".json")
    if cap.is_symlink() or not cap.is_file() or cap.stat().st_size > 8192:
        raise MediaTransportError("媒体测试scope nonce缺失或已消费")
    with cap.open("rb") as stream:
        raw = stream.read(8193)
    if len(raw) > 8192:
        raise MediaTransportError("媒体测试scope nonce超过上限")
    value = json.loads(raw)
    if (
        not isinstance(value, dict)
        or set(value) != {"schema", "parent_pid", "nonce", "only_origins", "spawn_pid", "launcher"}
        or value["schema"] != "cozone.media-test-scope.v1"
        or value["parent_pid"] != proof["parent_pid"]
        or value["nonce"] != proof["nonce"]
    ):
        raise MediaTransportError("媒体测试scope nonce身份无效")
    direct = (
        os.getppid() == proof["parent_pid"] and type(value["spawn_pid"]) is int and os.getpid() == value["spawn_pid"]
    )
    # Windows venv python.exe is a redirector. Its exact original Popen PID is
    # bound before stdin is sent; allow that one source-only link, never an
    # arbitrary ancestor or a change to the locked interpreter command.
    redirected = (
        os.name == "nt"
        and not getattr(sys, "frozen", False)
        and sys.prefix != sys.base_prefix
        and type(value["spawn_pid"]) is int
        and os.getppid() == value["spawn_pid"]
        and isinstance(value["launcher"], str)
        and Path(value["launcher"]).resolve() == Path(sys.executable).resolve()
    )
    if not direct and not redirected:
        raise MediaTransportError("媒体测试scope父进程链与本次spawn不符")
    request["_fixture_origins"] = _fixture_origins(value["only_origins"])
    cap.unlink()  # one-shot: only the child that consumes it may use loopback


def _file_call(operation, function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except OSError as exc:
        # This helper is used only around filesystem syscalls. Never call it
        # around a socket read, TLS operation, DNS lookup, or the whole transfer.
        if operation == "publish" and isinstance(exc, FileExistsError):
            raise
        disk = getattr(exc, "errno", None) in (_errno.ENOSPC, getattr(_errno, "EDQUOT", 122)) or getattr(
            exc, "winerror", None
        ) in (112, 39)
        raise MediaLocalError(
            local="disk" if disk else "root",
            operation=operation,
            errno=getattr(exc, "errno", None),
            winerror=getattr(exc, "winerror", None),
        ) from exc


@contextmanager
def _local_open(path, mode):
    stream = _file_call("open", path.open, mode)
    try:
        yield stream
    finally:
        _file_call("close", stream.close)


@dataclass(frozen=True)
class MetadataResponse:
    url: str
    body: bytes = field(repr=False)
    content_type: str = ""
    status: int = 200
    headers: dict = field(default_factory=dict)
    body_truncated: bool = False
    total_bytes: int | None = None


@dataclass(frozen=True)
class ResponseInfo:
    url: str
    content_type: str
    total_bytes: int | None
    status: int = 200
    headers: dict = field(default_factory=dict)
    prefix: bytes = field(default=b"", repr=False)


@dataclass(frozen=True)
class DownloadResult:
    url: str
    path: Path
    bytes_written: int
    content_type: str
    total_bytes: int | None
    sha256: str


def _check(cancel, deadline):
    stopped = cancel() if callable(cancel) else cancel.is_set() if cancel is not None else False
    if stopped:
        raise MediaCancelled("媒体请求已取消")
    if time.monotonic() >= deadline:
        raise MediaTransportError("媒体请求超过总时限")


def _timeout(value, maximum=86400):
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or not 0 < value <= maximum
    ):
        raise ValueError("媒体请求时限无效")
    return float(value)


def _size(value, maximum):
    if type(value) is not int or not 0 < value <= maximum:
        raise ValueError("媒体大小上限无效")
    return value


def _user_agent(value):
    """The only caller-supplied origin header: one bounded ASCII field value."""
    if (type(value) is not str or len(value) > MAX_USER_AGENT_BYTES
            or any(ord(char) < 32 or ord(char) > 126 for char in value)
            or (value and value != value.strip())):
        raise MediaTransportError("媒体客户端标识必须是不含控制字符的有界ASCII文本")
    return value


def _metadata_user_agent(request):
    if "user_agent" in request and request.get("operation") != "metadata":
        raise MediaTransportError("仅元数据请求接受客户端标识")
    return _user_agent(request.get("user_agent", ""))


def _safe_response_headers(response):
    return {
        name: str(response.headers[name])[:8192] for name in _SAFE_HEADERS if response.headers.get(name) is not None
    }


def _referer_origin(value):
    if not value:
        return ""
    # A signed page path/query must never be leaked in a Referer header.
    return _http._url(value)[4] + "/"


class _PayloadReader:
    """Keep framing lines bounded while media-specific readers enforce body caps."""

    def __init__(self, stream):
        self.stream, self.framing = stream, 0

    def read(self, amount=-1):
        if amount < 0:
            raise MediaTransportError("禁止无界读取媒体正文")
        return self.stream.read(amount)

    def read1(self, amount=-1):
        if amount < 0:
            raise MediaTransportError("禁止无界读取媒体正文")
        return self.stream.read1(amount)

    def readline(self, limit=-1):
        line = self.stream.readline(min(limit if limit >= 0 else 8193, 8193))
        self.framing += len(line)
        if len(line) > 8192 or self.framing > 1024 * 1024:
            raise MediaTransportError("媒体传输分块元数据超过上限")
        return line

    def __getattr__(self, name):
        return getattr(self.stream, name)


class _MediaResponse(_http._Response):
    def begin(self):
        super().begin()
        self.fp = _PayloadReader(self.fp.fp)


def _validate_response(response, max_bytes, metadata, *, check_size=True):
    lengths = response.headers.get_all("Content-Length", [])
    if len(lengths) > 1 or (lengths and (not lengths[0].isascii() or not lengths[0].isdigit())):
        raise MediaTransportError("媒体Content-Length无效或重复")
    total = int(lengths[0]) if lengths else None
    cap = max_bytes
    if check_size and total is not None and total > cap:
        raise MediaTransportError("媒体响应超过大小上限")
    transfer = response.headers.get_all("Transfer-Encoding", [])
    if transfer and (len(transfer) != 1 or transfer[0].strip().lower() != "chunked" or lengths):
        raise MediaTransportError("媒体响应传输编码含歧义")
    values = response.headers.get_all("Content-Encoding", [])
    encoding = (values[0] if values else "identity").strip().lower()
    if len(values) > 1 or encoding not in (("identity", "gzip", "deflate") if metadata else ("identity",)):
        raise MediaTransportError("媒体响应压缩编码不受支持")
    return total, encoding


def _payload_mime(value):
    mime = str(value).split(";", 1)[0].strip().lower()
    if mime in _PLAYLIST_MIMES:
        return False
    return mime.startswith(("audio/", "video/", "image/")) or mime in _BINARY_MEDIA_MIMES


def _open_response(request, deadline):
    current, _, _, _, initial_origin = _http._url(request["url"])
    referer = _referer_origin(request.get("referer", ""))
    proxy = _http._proxy(request.get("proxy"))
    user_agent = _metadata_user_agent(request)
    public_policy = request.get("_public_policy")
    redirects = retries = 0
    while True:
        _check(None, deadline)
        current, scheme, host, port, origin = _http._url(current)
        policy_headers = {}
        if public_policy is not None:
            from .public_source_session import worker_headers

            # Fixed endpoint validation precedes even DNS on every hop.
            policy_headers = worker_headers(public_policy, current)
        if request.get("_fixture_origins") and origin not in request["_fixture_origins"]:
            raise MediaTransportError("媒体测试origin不在隔离scope内")
        addresses = _http._resolve(host, port, request.get("allow_loopback", False))
        _check(None, deadline)
        connection = _http._PinnedConnection(host, port, addresses, scheme, deadline, None, proxy)
        # Media metadata has its own validated <=4 MiB cap. Wrapping the raw body
        # reader prevents the unrelated resource-search 2 MiB wire cap from
        # silently overriding a larger caller limit; header framing stays bounded.
        connection.response_class = _MediaResponse
        response = None
        handed_off = False
        try:
            connection.connect()
            if connection.sock:
                connection.sock.settimeout(min(request["io_timeout"], max(0.01, deadline - time.monotonic())))
            parts = urlsplit(current)
            target = urlunsplit(("", "", parts.path, parts.query, ""))
            if proxy and scheme == "http":
                ip = f"[{connection.selected_ip}]" if ":" in connection.selected_ip else connection.selected_ip
                target = urlunsplit((scheme, f"{ip}:{port}", parts.path, parts.query, ""))
            headers = {
                "Host": origin.split("://", 1)[1],
                "User-Agent": user_agent or "COZONE-Media/0.27",
                "Accept": "*/*",
                "Accept-Encoding": "gzip, deflate" if request["operation"] == "metadata" else "identity",
                "Connection": "close",
            }
            if proxy and scheme == "http" and proxy["authorization"]:
                headers["Proxy-Authorization"] = proxy["authorization"]
            # Origin-only Referer is bound to the exact initial target origin.
            if referer and origin == initial_origin:
                headers["Referer"] = referer
            headers.update(policy_headers)
            if public_policy is not None and public_policy["body"] is not None:
                connection.request(public_policy["method"], target, body=public_policy["body"], headers=headers)
            else:
                connection.request("GET", target, headers=headers)
            response = connection.getresponse()
            if public_policy is not None:
                from .public_source_session import worker_response

                worker_response(public_policy, response, current)
                if (public_policy["policy"] == "bilibili" and public_policy["endpoint"] == "home"
                        and response.status == 302):
                    # Bilibili issues visitor cookies on its locale redirect.
                    # No redirected URL is contacted or granted permission.
                    _validate_response(response, request["max_bytes"], True)
                    handed_off = True
                    return current, connection, response
                if (public_policy["policy"] in ("zlibrary", "cnhifi")
                        and response.status in (301, 302, 303, 307, 308)
                        and public_policy.get("capture_redirect")):
                    # The login POST ends in a redirect; capture its Set-Cookie
                    # state instead of re-POSTing to the redirect target.
                    _validate_response(response, request["max_bytes"], True)
                    handed_off = True
                    return current, connection, response
            if response.status in (301, 302, 303, 307, 308):
                locations = response.headers.get_all("Location", [])
                if len(locations) != 1 or redirects >= _http.MAX_REDIRECTS:
                    raise MediaTransportError("媒体重定向无效或超过上限")
                redirected = _http._url(urljoin(current, locations[0]))
                if scheme == "https" and redirected[1] != "https":
                    raise MediaTransportError("拒绝媒体HTTPS降级重定向")
                current, redirects = redirected[0], redirects + 1
                continue
            if response.status in (403, 429) and public_policy is not None and public_policy.get("policy") == "cnhifi":
                raise MediaTransportError(f"媒体返回HTTP {response.status}")
            if response.status == 429:
                delay = _http._retry_delay(response.headers.get("Retry-After"))
                if delay is None or delay > 3 or retries >= 1 or time.monotonic() + delay >= deadline:
                    raise MediaTransportError("媒体请求过于频繁（429），请稍后重试")
                end = time.monotonic() + delay
                while time.monotonic() < end:
                    _check(None, deadline)
                    time.sleep(min(0.05, max(0, end - time.monotonic())))
                retries += 1
                continue
            if response.status != 200:
                raise MediaTransportError(f"媒体返回HTTP {response.status}")
            binary_metadata = request["operation"] == "metadata" and _payload_mime(response.headers.get("Content-Type"))
            _validate_response(
                response, request["max_bytes"], request["operation"] == "metadata", check_size=not binary_metadata
            )
            handed_off = True
            return current, connection, response
        finally:
            if not handed_off:
                if response:
                    response.close()
                connection.close()


def _metadata_body(response, connection, request, deadline):
    total, encoding = _validate_response(response, request["max_bytes"], True)
    decoder = (
        zlib.decompressobj(16 + zlib.MAX_WBITS if encoding == "gzip" else zlib.MAX_WBITS)
        if encoding != "identity"
        else None
    )
    output = bytearray()
    wire = 0
    while True:
        _check(None, deadline)
        if connection.sock:
            connection.sock.settimeout(min(request["io_timeout"], max(0.01, deadline - time.monotonic())))
        chunk = response.read1(min(16384, request["max_bytes"] - wire + 1))
        if not chunk:
            break
        wire += len(chunk)
        if wire > request["max_bytes"]:
            raise MediaTransportError("媒体元数据压缩前超过上限")
        left = request["max_bytes"] - len(output)
        decoded = decoder.decompress(chunk, left + 1) if decoder else chunk
        if len(decoded) > left or (decoder and decoder.unconsumed_tail):
            raise MediaTransportError("媒体元数据解压后超过上限")
        output.extend(decoded)
    if total is not None and wire != total:
        raise MediaTransportError("媒体元数据正文不完整")
    if decoder and (not decoder.eof or decoder.unused_data):
        raise MediaTransportError("媒体元数据压缩正文不完整")
    return bytes(output)


def _stdio(stream):
    target = getattr(stream, "buffer", stream)
    if target is None:
        raise MediaTransportError("媒体后台标准输入输出不可用")
    return target


def _readline_bytes(limit):
    raw = _stdio(sys.stdin).readline(limit)
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    if not isinstance(raw, bytes) or len(raw) > limit:
        raise MediaTransportError("媒体后台输入字节协议无效")
    return raw


def _emit(value):
    raw = json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode("ascii") + b"\n"
    if len(raw) > MAX_PROTOCOL_LINE:
        raise MediaTransportError("媒体后台协议超过上限")
    stream = _stdio(sys.stdout)
    stream.write(raw.decode("ascii") if isinstance(stream, io.TextIOBase) else raw)
    stream.flush()


def _ack():
    raw = _readline_bytes(257)
    if raw != b'{"continue":true}\n':
        raise MediaCancelled("媒体请求已停止")


def _read_metadata_prefix(response, connection, request, deadline):
    """Return at most the caller's budget for signature checks, never a full stream."""
    prefix = bytearray()
    limit = min(PREFIX_BYTES, request["max_bytes"])
    while len(prefix) < limit:
        _check(None, deadline)
        if connection.sock:
            connection.sock.settimeout(min(request["io_timeout"], max(0.01, deadline - time.monotonic())))
        chunk = response.read1(limit - len(prefix))
        if not chunk:
            break
        prefix.extend(chunk)
    return bytes(prefix)


def _read_prefix(response, connection, request, deadline):
    prefix = bytearray()
    while len(prefix) < PREFIX_BYTES:
        _check(None, deadline)
        if connection.sock:
            connection.sock.settimeout(min(request["io_timeout"], max(0.01, deadline - time.monotonic())))
        chunk = response.read1(min(PREFIX_BYTES - len(prefix), request["max_bytes"] - len(prefix) + 1))
        if not chunk:
            break
        prefix.extend(chunk)
        if len(prefix) > request["max_bytes"]:
            raise MediaTransportError("媒体超过大小上限")
    return bytes(prefix)


def _owned_temp(request):
    temp = Path(request["temp"])
    nonce = request["nonce"]
    if (
        not temp.is_absolute()
        or not isinstance(nonce, str)
        or len(nonce) != 32
        or any(char not in "0123456789abcdef" for char in nonce)
        or not temp.name.endswith("." + nonce + ".ogmedia")
        or temp.is_symlink()
    ):
        raise MediaTransportError("媒体临时文件身份无效")
    identity = _file_call("stat", temp.stat)
    if (
        not stat.S_ISREG(identity.st_mode)
        or identity.st_size
        or (identity.st_dev, identity.st_ino) != (request["temp_dev"], request["temp_ino"])
    ):
        raise MediaTransportError("媒体临时文件已被替换")
    return temp


def _download_body(final_url, response, connection, request, deadline):
    total, _encoding = _validate_response(response, request["max_bytes"], False)
    temp = _owned_temp(request)
    prefix = _read_prefix(response, connection, request, deadline)
    _emit(
        {
            "type": "response",
            "url": final_url,
            "status": response.status,
            "content_type": response.headers.get("Content-Type", ""),
            "total_bytes": total,
            "headers": _safe_response_headers(response),
            "prefix": base64.b64encode(prefix).decode("ascii"),
        }
    )
    _ack()
    written = 0
    digest = hashlib.sha256()
    with _local_open(temp, "r+b") as stream:
        identity = _file_call("stat", os.fstat, stream.fileno())
        if identity.st_size or (identity.st_dev, identity.st_ino) != (request["temp_dev"], request["temp_ino"]):
            raise MediaTransportError("媒体临时文件打开前已被替换")
        pending = bytes(prefix)
        while True:
            _check(None, deadline)
            if not pending:
                if connection.sock:
                    connection.sock.settimeout(min(request["io_timeout"], max(0.01, deadline - time.monotonic())))
                pending = response.read1(min(CHUNK_BYTES, request["max_bytes"] - written + 1))
            if not pending:
                break
            if written + len(pending) > request["max_bytes"]:
                raise MediaTransportError("媒体超过大小上限")
            _emit({"type": "charge", "bytes": len(pending)})
            _ack()
            if _file_call("write", stream.write, pending) != len(pending):
                raise MediaLocalError("媒体文件写入不完整", local="root", operation="write")
            digest.update(pending)
            written += len(pending)
            _emit({"type": "progress", "downloaded": written, "total": total})
            pending = b""
        if total is not None and written != total:
            raise MediaTransportError("媒体正文不完整")
        _file_call("flush", stream.flush)
        _file_call("fsync", os.fsync, stream.fileno())
    return {
        "type": "result",
        "operation": "download",
        "url": final_url,
        "bytes_written": written,
        "content_type": response.headers.get("Content-Type", ""),
        "total_bytes": total,
        "sha256": digest.hexdigest(),
    }


def worker_main():
    """Internal frozen/source helper entry; no Qt, settings or account imports."""
    connection = response = None
    try:
        raw = _readline_bytes(MAX_REQUEST_BYTES + 1)
        if len(raw) > MAX_REQUEST_BYTES or not raw.endswith(b"\n"):
            raise MediaTransportError("媒体后台请求无效")
        request = json.loads(raw)
        if (
            request.get("operation") not in ("metadata", "download", "probe")
            or type(request.get("allow_loopback")) is not bool
        ):
            raise MediaTransportError("媒体后台操作无效")
        _metadata_user_agent(request)  # strict before scope, file or network access
        if "public_session" in request or "_public_policy" in request or "zlib_session" in request or "cnhifi_session" in request:
            # Caller-provided private context is not trusted, even if otherwise
            # shaped like a policy. The only context is freshly validated here.
            if "_public_policy" in request:
                raise MediaTransportError("公开来源内部策略不能由调用者提供")
            if "zlib_session" in request:
                from .zlib_account import worker_policy as zlib_worker_policy

                request["_public_policy"] = zlib_worker_policy(request)
            elif "cnhifi_session" in request:
                from .cnhifi_account import worker_policy as cnhifi_worker_policy

                request["_public_policy"] = cnhifi_worker_policy(request)
            else:
                from .public_source_session import worker_policy

                request["_public_policy"] = worker_policy(request)
        request["timeout"] = _timeout(request["timeout"])
        request["io_timeout"] = _timeout(request["io_timeout"], 60)
        request["max_bytes"] = _size(
            request["max_bytes"], MAX_METADATA_BYTES if request["operation"] == "metadata" else MAX_DOWNLOAD_BYTES
        )
        _consume_fixture_scope(request)  # precedes any network request or target-file stat
        if request["operation"] == "download":
            _owned_temp(request)  # reject an invalid file identity before any network request
        deadline = time.monotonic() + request["timeout"]
        final_url, connection, response = _open_response(request, deadline)
        if request["operation"] == "metadata":
            binary_metadata = _payload_mime(response.headers.get("Content-Type"))
            total, _encoding = _validate_response(response, request["max_bytes"], True, check_size=not binary_metadata)
            if binary_metadata:
                body = (
                    _read_metadata_prefix(response, connection, request, deadline)
                    if request.get("binary_prefix")
                    else b""
                )
            else:
                body = _metadata_body(response, connection, request, deadline)
            result = {
                "type": "result",
                "operation": "metadata",
                "url": final_url,
                "body": base64.b64encode(body).decode("ascii"),
                "content_type": response.headers.get("Content-Type", ""),
                "status": response.status,
                "headers": _safe_response_headers(response),
                "body_truncated": binary_metadata,
                "total_bytes": total,
            }
            if request.get("_public_policy") is not None:
                from .public_source_session import worker_result

                result["public_session_state"] = worker_result(request["_public_policy"], body)
        elif request["operation"] == "probe":
            total, _encoding = _validate_response(response, request["max_bytes"], False)
            result = {
                "type": "result",
                "operation": "probe",
                "url": final_url,
                "prefix": base64.b64encode(_read_prefix(response, connection, request, deadline)).decode("ascii"),
                "content_type": response.headers.get("Content-Type", ""),
                "total_bytes": total,
                "status": response.status,
                "headers": _safe_response_headers(response),
            }
        else:
            result = _download_body(final_url, response, connection, request, deadline)
        _emit(result)
        return 0
    except BaseException as exc:
        if isinstance(exc, (MediaTransportError, _http.ResourceFetchError)):
            message = str(exc)[:300]
        else:
            message = "媒体网络、TLS、文件或后台协议失败"
        try:
            failure = {"type": "error", "error": message, "canceled": isinstance(exc, MediaCancelled)}
            if isinstance(exc, MediaLocalError):
                failure.update(local=exc.local, operation=exc.operation, errno=exc.errno, winerror=exc.winerror)
            _emit(failure)
        except (OSError, MediaTransportError):
            pass
        return 1
    finally:
        if response:
            response.close()
        if connection:
            connection.close()


def _worker_command():
    if getattr(sys, "frozen", False):
        return [sys.executable, "--media-transport-worker"]
    return [sys.executable, "-s", "-B", "-X", "utf8", "-m", "cozone.core.media_transport", "--worker"]


def _environment():
    env = os.environ.copy()
    for key in list(env):
        if key.upper() in (
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
            "NO_PROXY",
            "PYTHONPATH",
            "PYTHONHOME",
            "SSLKEYLOGFILE",
            "REQUESTS_CA_BUNDLE",
            "CURL_CA_BUNDLE",
            "SSL_CERT_FILE",
            "SSL_CERT_DIR",
        ):
            del env[key]
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _run_owned(
    request, *, cancel=None, deadline, allow_loopback=False, on_progress=None, budget_hook=None, response_check=None
):
    """Explicit loopback capability is private and used only by injected fixtures."""
    _check(cancel, deadline)
    _raise_if_faulted()
    if type(allow_loopback) is not bool:
        raise ValueError("媒体测试网络能力无效")
    if not _SLOTS.acquire(blocking=False):
        raise MediaTransportError("媒体后台物理请求槽已满")
    process = reader = writer = scope_lease = None
    messages = queue.Queue(maxsize=8)
    writes = queue.Queue(maxsize=2)
    reader_stop = threading.Event()
    writer_stop = threading.Event()
    output_error = threading.Event()
    writer_error = threading.Event()
    result = None
    active_scope = _FIXTURE_SCOPE.get()
    request = dict(
        request,
        allow_loopback=allow_loopback or active_scope is not None,
        timeout=max(0.001, deadline - time.monotonic()),
    )
    response_seen = False
    charged = downloaded = 0
    callback_error = None

    def call_callback(callback, *args):
        nonlocal callback_error
        try:
            return callback(*args)
        except BaseException as exc:
            callback_error = exc
            raise

    def check():
        nonlocal callback_error
        try:
            _check(cancel, deadline)
        except BaseException as exc:
            if not isinstance(exc, MediaTransportError):
                callback_error = exc
            raise

    def send(data):
        while True:
            check()
            if writer_error.is_set():
                raise MediaTransportError("媒体后台输入管道失败")
            try:
                writes.put(data, timeout=0.05)
                return
            except queue.Full:
                pass

    try:
        environment = _environment()
        if request["allow_loopback"]:
            scope_lease = _FixtureLease(active_scope)
            request["fixture_scope"] = scope_lease.proof
            environment.update(scope_lease.environment)
        raw = json.dumps(request, ensure_ascii=True, separators=(",", ":")).encode("ascii") + b"\n"
        if len(raw) > MAX_REQUEST_BYTES:
            raise MediaTransportError("媒体后台请求超过上限")
        kwargs = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
        process = subprocess.Popen(
            _worker_command(),
            cwd=str(Path(__file__).resolve().parents[2]),
            env=environment,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            # A killed child can leave an unwritten BufferedWriter tail whose
            # close() retries a flush on Windows. Own raw pipes instead.
            bufsize=0,
            **kwargs,
        )
        # Buffer reads only: raw input must never retry a pending flush after
        # cancellation, while protocol lines should not need one syscall/byte.
        if isinstance(process.stdout, io.RawIOBase):
            process.stdout = io.BufferedReader(process.stdout)
        if scope_lease is not None:
            scope_lease.bind(process)  # no request byte is sent before this exact-PID binding

        def read_output():
            try:
                while not reader_stop.is_set():
                    line = process.stdout.readline(MAX_PROTOCOL_LINE + 1)
                    if not line:
                        break
                    if len(line) > MAX_PROTOCOL_LINE or not line.endswith(b"\n"):
                        output_error.set()
                        break
                    value = json.loads(line)
                    if not isinstance(value, dict):
                        raise ValueError("invalid protocol object")
                    while not reader_stop.is_set():
                        try:
                            messages.put(value, timeout=0.05)
                            break
                        except queue.Full:
                            pass
            except (OSError, ValueError):
                if not reader_stop.is_set():
                    output_error.set()

        def write_input():
            try:
                while not writer_stop.is_set():
                    try:
                        pending = writes.get(timeout=0.05)
                    except queue.Empty:
                        continue
                    pending = memoryview(pending)
                    while pending and not writer_stop.is_set():
                        written = process.stdin.write(pending)
                        if not written:
                            raise OSError("media helper input pipe made no progress")
                        pending = pending[written:]
                    process.stdin.flush()
            except (OSError, ValueError):
                if not writer_stop.is_set():
                    writer_error.set()

        reader = threading.Thread(target=read_output, name="COZONE-media-protocol", daemon=False)
        writer = threading.Thread(target=write_input, name="COZONE-media-input", daemon=False)
        reader.start()
        writer.start()
        send(raw)
        while True:
            check()
            if writer_error.is_set():
                raise MediaTransportError("媒体后台输入管道失败")
            if output_error.is_set():
                raise MediaTransportError("媒体后台返回无效或过大响应")
            try:
                value = messages.get(timeout=0.05)
            except queue.Empty:
                if process.poll() is not None and not reader.is_alive() and messages.empty():
                    break
                continue
            kind = value.get("type")
            if kind == "error":
                if value.get("local") in ("disk", "root"):
                    raise MediaLocalError(
                        str(value.get("error", "媒体本地文件失败"))[:300],
                        local=value["local"],
                        operation=value.get("operation", ""),
                        errno=value.get("errno"),
                        winerror=value.get("winerror"),
                    )
                error = MediaCancelled if value.get("canceled") else MediaTransportError
                raise error(str(value.get("error", "媒体后台请求失败"))[:300])
            if result is not None:
                raise MediaTransportError("媒体后台结果之后仍有数据")
            if kind == "response" and request["operation"] == "download" and not response_seen:
                prefix = base64.b64decode(value["prefix"], validate=True)
                if len(prefix) > PREFIX_BYTES:
                    raise MediaTransportError("媒体识别前缀超过上限")
                meta = ResponseInfo(
                    value["url"], value["content_type"], value["total_bytes"], value["status"], value["headers"], prefix
                )
                if response_check is not None:
                    call_callback(response_check, meta)
                check()
                response_seen = True
            elif kind == "charge" and response_seen:
                count = value.get("bytes")
                if type(count) is not int or not 0 < count <= CHUNK_BYTES or charged != downloaded:
                    raise MediaTransportError("媒体后台计费协议无效")
                if charged + count > request["max_bytes"]:
                    raise MediaTransportError("媒体超过大小上限")
                if budget_hook is not None:
                    call_callback(budget_hook, count)
                check()
                charged += count
            elif kind == "progress" and response_seen:
                if type(value.get("downloaded")) is not int or value["downloaded"] != charged or charged <= downloaded:
                    raise MediaTransportError("媒体后台进度协议无效")
                downloaded = charged
                if on_progress is not None:
                    call_callback(on_progress, downloaded, value.get("total"))
                continue
            elif kind == "result" and value.get("operation") == request["operation"]:
                if request["operation"] == "download" and (
                    not response_seen or value.get("bytes_written") != downloaded
                ):
                    raise MediaTransportError("媒体后台结果与实际进度不符")
                result = value
                continue
            else:
                raise MediaTransportError("媒体后台协议顺序无效")
            send(b'{"continue":true}\n')
        check()
        if process.returncode != 0 or result is None:
            raise MediaTransportError("媒体后台进程未正常完成")
        _http._url(result["url"])
        return result
    except (OSError, KeyError, TypeError, ValueError) as exc:
        if callback_error is exc:
            raise
        raise MediaTransportError("媒体后台协议、文件或进程失败") from exc
    finally:
        operation_error = sys.exc_info()[1]
        cleanup_ok = False
        try:
            reader_stop.set()
            writer_stop.set()
            if process is not None:
                if process.poll() is None:
                    process.kill()
                process.wait()
                for thread in (reader, writer):
                    if thread is not None:
                        thread.join(timeout=3)
                        if thread.is_alive():
                            raise MediaTransportError("媒体后台管道线程未退出")
                for stream in (process.stdin, process.stdout, process.stderr):
                    if stream is not None:
                        stream.close()
                handle = getattr(process, "_handle", None)
                if handle is not None and not getattr(handle, "closed", False):
                    handle.Close()
            if scope_lease is not None:
                scope_lease.release()
            cleanup_ok = True
        except BaseException as exc:
            ownership = {
                "process": process,
                "reader": reader,
                "writer": writer,
                "original_error": exc,
                "operation_error": operation_error,
                "fixture_scope": scope_lease,
            }
            if request.get("operation") == "download" and isinstance(request.get("temp"), str):
                ownership.update(
                    temporary=Path(request["temp"]), temp_identity=(request.get("temp_dev"), request.get("temp_ino"))
                )
            failure = MediaCleanupError(ownership=ownership)
            _RETAINED_CLEANUPS.append(failure)
            raise failure from exc
        finally:
            if cleanup_ok:
                _SLOTS.release()
            else:
                # Unknown ownership must retain physical capacity, not merely
                # mark a UI operation canceled and allow another worker to start.
                _CONTAINMENT_FAULT.set()


def fetch_metadata(url, *, referer="", cancel=None, timeout=25, max_bytes=4194304, proxy=None, user_agent="",
                   io_timeout=3.0, binary_prefix=False):
    """Fetch text/manifest metadata; binary media returns only a bounded prefix.

    Binary responses are marked body_truncated=True and are never downloaded in
    full. Use probe_media when only headers and a <=4096-byte prefix are needed.
    An explicit local HTTP core proxy is supported;
    other proxy modes fail closed rather than falling back to direct traffic.
    io_timeout bounds an individual blocking read; the independent total
    deadline and owned-worker cancellation still bound the whole operation.
    """
    deadline = time.monotonic() + _timeout(timeout)
    maximum = _size(max_bytes, MAX_METADATA_BYTES)
    client_id = _user_agent(user_agent)
    idle = _timeout(io_timeout, 60)
    try:
        normalized = _http._url(url)[0]
        _referer_origin(referer)
        _http._proxy(proxy)
        request = {
            "operation": "metadata",
            "url": normalized,
            "referer": referer,
            "max_bytes": maximum,
            "io_timeout": idle,
            "proxy": proxy,
        }
        if binary_prefix:
            request["binary_prefix"] = True
        if client_id:
            request["user_agent"] = client_id
        result = _run_owned(
            request,
            cancel=cancel,
            deadline=deadline,
        )
        body = base64.b64decode(result["body"], validate=True)
        if len(body) > maximum:
            raise MediaTransportError("媒体元数据超过上限")
        return MetadataResponse(
            result["url"],
            body,
            result["content_type"],
            result["status"],
            result["headers"],
            result["body_truncated"],
            result["total_bytes"],
        )
    except _http.ResourceFetchError as exc:
        raise MediaTransportError(str(exc)) from None


def probe_media(url, *, referer="", cancel=None, timeout=25, proxy=None, io_timeout=3.0, zlib_session=None):
    """Return headers and <=4096 bytes; close without a file or full media read."""
    deadline = time.monotonic() + _timeout(timeout)
    idle = _timeout(io_timeout, 60)
    if zlib_session is not None and (not isinstance(zlib_session, dict)
                                     or zlib_session.get("policy") != "zlibrary"):
        raise ValueError("媒体会话策略无效")
    try:
        normalized = _http._url(url)[0]
        _referer_origin(referer)
        _http._proxy(proxy)
        request = {
            "operation": "probe",
            "url": normalized,
            "referer": referer,
            "max_bytes": MAX_DOWNLOAD_BYTES,
            "io_timeout": idle,
            "proxy": proxy,
        }
        if zlib_session is not None:
            request["zlib_session"] = zlib_session
        result = _run_owned(
            request,
            cancel=cancel,
            deadline=deadline,
        )
        prefix = base64.b64decode(result["prefix"], validate=True)
        if len(prefix) > PREFIX_BYTES:
            raise MediaTransportError("媒体探测前缀超过上限")
        return ResponseInfo(
            result["url"], result["content_type"], result["total_bytes"], result["status"], result["headers"], prefix
        )
    except _http.ResourceFetchError as exc:
        raise MediaTransportError(str(exc)) from None


def _validate_publish_identity(info, original, expected_size):
    if (not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
            or (info.st_dev, info.st_ino) != (original.st_dev, original.st_ino)
            or info.st_size != expected_size):
        raise MediaTransportError("媒体发布前临时文件身份或大小已改变")


def _verify_before_publish(temporary, original, result, cancel, deadline):
    """A validator may inspect bytes, never replace or mutate the selected file."""
    _check(cancel, deadline)
    expected_size = result["bytes_written"]
    expected_hash = result["sha256"]
    if not isinstance(expected_hash, str) or re.fullmatch(r"[0-9a-f]{64}", expected_hash) is None:
        raise MediaTransportError("媒体发布前字节校验值无效")

    def unchanged(info):
        _validate_publish_identity(info, original, expected_size)

    unchanged(_file_call("stat", temporary.lstat))
    digest = hashlib.sha256()
    count = 0
    with _local_open(temporary, "rb") as stream:
        unchanged(_file_call("stat", os.fstat, stream.fileno()))
        while True:
            _check(cancel, deadline)
            chunk = _file_call("read", stream.read, min(CHUNK_BYTES, expected_size - count + 1))
            if not chunk:
                break
            count += len(chunk)
            if count > expected_size:
                raise MediaTransportError("媒体发布前文件内容超过实际下载大小")
            digest.update(chunk)
        unchanged(_file_call("stat", os.fstat, stream.fileno()))
    _check(cancel, deadline)
    unchanged(_file_call("stat", temporary.lstat))
    if count != expected_size or digest.hexdigest() != expected_hash:
        raise MediaTransportError("媒体发布前文件内容已改变")


def download_to(
    url,
    path,
    *,
    referer="",
    cancel=None,
    on_progress=None,
    budget_hook=None,
    response_check=None,
    timeout=3600,
    max_bytes=1073741824,
    io_timeout=3.0,
    proxy=None,
    before_publish=None,
    zlib_session=None,
):
    """Stream to a fresh path atomically; callbacks execute in the caller thread.

    on_progress(downloaded, total) reports cumulative written payload bytes.
    budget_hook(chunk_bytes) runs before each write; response_check(ResponseInfo)
    sees safe headers and <=4096 prefix bytes before any payload is written.
    before_publish(owned_temp_path) may read the completed payload after worker
    cleanup; its original bytes, identity and deadline are rechecked before the
    exclusive publish. This trusted callback is never serialized to a worker.
    It must raise to reject the payload; its return value is ignored.
    No resume or overwrite is implied. Failure removes only this call's own temp.
    """
    if before_publish is not None and not callable(before_publish):
        raise TypeError("媒体发布前验证必须是可调用对象")
    if zlib_session is not None and (not isinstance(zlib_session, dict)
                                     or zlib_session.get("policy") != "zlibrary"):
        raise ValueError("媒体会话策略无效")
    deadline = time.monotonic() + _timeout(timeout)
    maximum = _size(max_bytes, MAX_DOWNLOAD_BYTES)
    idle = _timeout(io_timeout, 60)
    try:
        normalized = _http._url(url)[0]
        _referer_origin(referer)
        _http._proxy(proxy)
    except _http.ResourceFetchError as exc:
        raise MediaTransportError(str(exc)) from None
    _check(cancel, deadline)
    _raise_if_faulted()  # no new temp may be allocated for a previously latched fault
    destination = Path(path).absolute()
    if _file_call("stat", destination.exists) or _file_call("stat", destination.is_symlink):
        raise FileExistsError("媒体目标已存在，未覆盖")
    parent = _file_call("root", destination.parent.resolve, strict=True)
    destination = parent / destination.name
    nonce = secrets.token_hex(16)
    descriptor, name = _file_call(
        "create", tempfile.mkstemp, prefix="." + destination.name + ".", suffix="." + nonce + ".ogmedia", dir=parent
    )
    _file_call("close", os.close, descriptor)
    temporary = Path(name)
    original = _file_call("stat", temporary.stat)
    try:
        result = _run_owned(
            {
                "operation": "download",
                "url": normalized,
                "referer": referer,
                "max_bytes": maximum,
                "io_timeout": idle,
                "temp": str(temporary),
                "nonce": nonce,
                "proxy": proxy,
                "temp_dev": original.st_dev,
                "temp_ino": original.st_ino,
                **({"zlib_session": zlib_session} if zlib_session is not None else {}),
            },
            cancel=cancel,
            deadline=deadline,
            on_progress=on_progress,
            budget_hook=budget_hook,
            response_check=response_check,
        )
        _check(cancel, deadline)
        current = _file_call("stat", temporary.stat)
        if (
            temporary.is_symlink()
            or (current.st_dev, current.st_ino) != (original.st_dev, original.st_ino)
            or current.st_size != result["bytes_written"]
        ):
            raise MediaTransportError("媒体临时文件大小与实际结果不符")
        if before_publish is not None:
            # The process/pipe/handle cleanup has completed in _run_owned's
            # finally before this validator sees the owned staging path.
            _validate_publish_identity(_file_call("stat", temporary.lstat), original, result["bytes_written"])
            _check(cancel, deadline)
            before_publish(temporary)
            _verify_before_publish(temporary, original, result, cancel, deadline)
        # Windows rename is atomic and refuses an existing target. POSIX link is
        # likewise exclusive; unlike replace neither can destroy a raced-in file.
        if os.name == "nt":
            _file_call("publish", os.rename, temporary, destination)
        else:
            _file_call("publish", os.link, temporary, destination)
            _file_call("remove", temporary.unlink)
        return DownloadResult(
            result["url"],
            destination,
            result["bytes_written"],
            result["content_type"],
            result["total_bytes"],
            result["sha256"],
        )
    finally:
        pending_error = sys.exc_info()[1]
        retained = getattr(pending_error, "ownership", {})
        if (
            getattr(pending_error, "cleanup_uncertain", False)
            and retained.get("temporary") == temporary
            and retained.get("temp_identity") == (original.st_dev, original.st_ino)
        ):
            # A possibly live child may still hold/write this file. Preserve
            # both ownership and the typed uncertainty; unlink must not mask it.
            pass
        else:
            try:
                if _file_call("stat", temporary.exists) and not _file_call("stat", temporary.is_symlink):
                    current = _file_call("stat", temporary.stat)
                    if (current.st_dev, current.st_ino) == (original.st_dev, original.st_ino):
                        _file_call("remove", temporary.unlink)
            except MediaLocalError as exc:
                if pending_error is None:
                    raise
                # Keep the original disk/cancel error primary. Cleanup trouble
                # is a separate local-file fact, not a new platform failure.
                pending_error.file_cleanup_error = exc


if __name__ == "__main__":
    raise SystemExit(worker_main() if sys.argv[1:] == ["--worker"] else 2)
