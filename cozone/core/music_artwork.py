"""SSRF-safe binary album cover fetcher and multi-source cover URL resolver.

Fixes the 0-byte cover bug caused by text-oriented metadata transports dropping
``image/*`` binary bodies. Every network hop validates the target URL with
:func:`cozone.core.live_catalog.validate_public_http_url` and pins the socket
to numeric addresses returned by :func:`cozone.core.live_catalog.resolve_public_addresses`,
retaining the original ``Host`` header and TLS SNI.

All public entry points never raise; failures return ``b""`` or ``""``.
"""
from __future__ import annotations

from collections import OrderedDict
from collections.abc import Sequence
import base64
import errno
import hashlib
from html import unescape
import http.client
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import socket
import ssl
import struct
import tempfile
import threading
import time
from urllib.parse import unquote, urlencode, urljoin, urlsplit, urlunsplit
import zlib

from . import durable
from . import settings as _settings
from .live_catalog import PublicHTTPURLError, resolve_public_addresses, validate_public_http_url

MAX_COVER_BYTES = int(2.5 * 1024 * 1024)  # 2,621,440 bytes strict cap
_MAX_JSON_BYTES = 512 * 1024
_MAX_REDIRECTS = 3
_CHUNK_BYTES = 65536
_RAM_COVER_MAX = 64
_RAM_URL_MAX = 512
_URL_HIT_TTL_S = 86400.0
_URL_MISS_TTL_S = 300.0
_DISK_CACHE_MAX_FILES = 600

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

_QQ_MID_RE = re.compile(r"^[A-Za-z0-9]{8,32}$")
_QQ_COVER_SIZE_RE = re.compile(r"T002R(\d+)x(\d+)M000", re.IGNORECASE)
_QQ_ANY_COVER_SIZE_RE = re.compile(r"(T00[12])R(\d+)x(\d+)M000", re.IGNORECASE)
_QQ_CHART_BANNER_RE = re.compile(r"T003R\d+x\d+M000", re.IGNORECASE)
_QQ_EMPTY_MID_RE = re.compile(
    r"T00[12]R\d+x\d+M000(?:0{8,})?(?:\.[a-z0-9]+|[_?]|$)",
    re.IGNORECASE,
)
_NETEASE_PARAM_RE = re.compile(r"([?&])param=\d+y\d+", re.IGNORECASE)
_NETEASE_PARAM_SIZE_RE = re.compile(r"([?&])param=(\d+)y(\d+)", re.IGNORECASE)
_ITUNES_SIZE_RE = re.compile(r"/\d+x\d+(?:bb|bf|sr|SC\.DN01)?(\.[a-z0-9]+)$", re.IGNORECASE)
_ITUNES_SIZE_DIM_RE = re.compile(
    r"/(\d+)x(\d+)(?:bb|bf|sr|SC\.DN01)?(\.[a-z0-9]+)$",
    re.IGNORECASE,
)
_DEEZER_SIZE_RE = re.compile(r"/(\d+)x(\d+)-(\d+-\d+-\d+-\d+\.[a-z0-9]+)$", re.IGNORECASE)
_MBID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)

_STALE_QQ_CHART_MIDS: frozenset[str] = frozenset({
    "004HBYNq1hWyog",
    "003YNxlZ1Pgesz",
    "001UIpvk2l4a4r",
    "002tLtYc18Oqpk",
    "004KkjlE2a0HMn",
    "003DRViX1NWBMv",
    "003oAw6425mhZF",
    "001b0tGv2z1vzk",
    "002JqxlP429Jcv",
    "004ShuFM2pRvIa",
})
_STALE_NETEASE_PLACEHOLDER_IDS: frozenset[str] = frozenset({
    "109951162868128395",
    "109951162868126486",
    "19124905253588326",
    "109951163111116186",
})
_STALE_COVER_BASENAME_TOKENS: tuple[str, ...] = (
    "default_album",
    "default_cover",
    "default_pic",
    "album_300_default",
    "album_default",
    "player_cover",
    "no_cover",
    "nocover",
    "no_pic",
    "nopic",
    "placeholder_cover",
    "missing_cover",
)
_STALE_BROKEN_BASENAMES: frozenset[str] = frozenset({
    "404.jpg",
    "404.png",
    "404.webp",
    "null.jpg",
    "null.png",
    "undefined.jpg",
    "undefined.png",
    "none.jpg",
    "none.png",
    ".jpg",
    ".png",
    ".webp",
})
_DEFAULT_AMBIENT_RGB: tuple[int, int, int] = (36, 40, 48)

_COVER_RAM_LOCK = threading.Lock()
_COVER_RAM: OrderedDict[str, bytes] = OrderedDict()

_URL_RAM_LOCK = threading.Lock()
_URL_RAM: OrderedDict[tuple[str, str, str, str, str], tuple[float, str]] = OrderedDict()

_FAST_URL_RAM_LOCK = threading.Lock()
_FAST_URL_RAM: OrderedDict[tuple[str, str], tuple[float, str]] = OrderedDict()

_DEAD_URL_LOCK = threading.Lock()
_DEAD_COVER_URLS: OrderedDict[str, float] = OrderedDict()
_DEAD_URL_TTL_S = 600.0
_DEAD_URL_MAX = 256

_LRC_RAM_LOCK = threading.Lock()
_LRC_RAM: OrderedDict[tuple[str, str], tuple[float, str]] = OrderedDict()
_LRC_RAM_MAX = 128
_MAX_LRC_CHARS = 256 * 1024
_LRC_TIMESTAMP_RE = re.compile(r"\[\d{1,3}:\d{2}(?:\.\d{1,3})?\]")

_KUWO_SHORT_COVER_RE = re.compile(r"^\d{2,4}/([\w/.-]{4,200}\.(?:jpg|jpeg|png|webp))$", re.IGNORECASE)
_KUWO_SIZE_SEG_RE = re.compile(r"(/star/albumcover/)(?:70|120|240|300)/", re.IGNORECASE)

# Curated text-free studio vinyl & acoustic prism palettes:
# (bg_top, bg_mid, bg_bot, prism_primary, metal_highlight, platter_tint)
_ACOUSTIC_DARK_PALETTES: tuple[
    tuple[
        tuple[int, int, int],
        tuple[int, int, int],
        tuple[int, int, int],
        tuple[int, int, int],
        tuple[int, int, int],
        tuple[int, int, int],
    ],
    ...,
] = (
    ((22, 18, 28), (38, 26, 44), (12, 11, 18), (232, 182, 108), (242, 212, 148), (18, 17, 22)),
    ((14, 22, 38), (24, 38, 64), (10, 14, 24), (118, 182, 246), (218, 228, 242), (16, 19, 26)),
    ((28, 16, 20), (52, 24, 32), (16, 10, 14), (236, 134, 144), (238, 204, 144), (22, 16, 19)),
    ((14, 28, 26), (22, 48, 44), (9, 18, 18), (104, 214, 182), (226, 204, 152), (15, 22, 21)),
    ((30, 22, 14), (54, 36, 20), (18, 13, 9), (240, 174, 92), (246, 220, 162), (22, 18, 15)),
    ((20, 20, 34), (36, 34, 62), (12, 12, 22), (176, 150, 248), (222, 228, 240), (17, 17, 24)),
    ((18, 24, 30), (30, 42, 52), (11, 15, 20), (128, 206, 228), (224, 232, 240), (16, 19, 23)),
    ((32, 18, 16), (58, 30, 24), (18, 11, 10), (242, 154, 112), (242, 214, 156), (23, 17, 16)),
    ((16, 26, 20), (28, 46, 34), (10, 16, 13), (154, 216, 142), (234, 210, 154), (16, 21, 18)),
    ((24, 22, 26), (42, 38, 46), (14, 13, 17), (218, 188, 136), (232, 236, 244), (19, 19, 22)),
    ((16, 20, 40), (28, 36, 72), (10, 12, 24), (156, 176, 252), (236, 212, 158), (16, 18, 26)),
    ((28, 20, 26), (48, 32, 44), (16, 12, 16), (226, 156, 184), (236, 218, 172), (21, 17, 21)),
)

_ACOUSTIC_LIGHT_PALETTES: tuple[
    tuple[
        tuple[int, int, int],
        tuple[int, int, int],
        tuple[int, int, int],
        tuple[int, int, int],
        tuple[int, int, int],
        tuple[int, int, int],
    ],
    ...,
] = (
    ((250, 246, 239), (244, 236, 224), (235, 225, 211), (186, 134, 62), (168, 132, 74), (194, 186, 174)),
    ((242, 247, 253), (230, 239, 250), (218, 230, 245), (66, 120, 194), (124, 140, 162), (182, 192, 206)),
    ((252, 243, 245), (246, 231, 235), (238, 220, 225), (186, 84, 104), (168, 132, 82), (196, 184, 188)),
    ((240, 249, 246), (228, 243, 238), (216, 235, 229), (48, 138, 114), (156, 132, 78), (182, 196, 192)),
    ((253, 248, 238), (246, 237, 220), (238, 226, 206), (188, 118, 46), (168, 132, 72), (196, 188, 174)),
    ((247, 244, 253), (238, 232, 249), (228, 220, 244), (122, 86, 188), (132, 138, 160), (188, 184, 204)),
    ((240, 248, 252), (228, 242, 248), (216, 234, 242), (52, 132, 158), (126, 142, 156), (182, 194, 202)),
    ((253, 245, 241), (247, 234, 228), (239, 223, 215), (188, 96, 66), (168, 132, 80), (196, 186, 180)),
    ((244, 249, 242), (233, 243, 231), (222, 236, 220), (76, 138, 72), (158, 132, 82), (186, 196, 184)),
    ((248, 249, 251), (239, 241, 246), (230, 233, 240), (156, 126, 78), (132, 140, 154), (190, 194, 202)),
    ((244, 245, 253), (233, 236, 250), (222, 226, 245), (84, 98, 188), (158, 132, 82), (186, 188, 206)),
    ((251, 245, 249), (244, 233, 240), (236, 222, 231), (166, 86, 128), (160, 132, 84), (196, 186, 192)),
)


def is_valid_image_bytes(data: bytes) -> bool:
    """Return True if *data* starts with JPEG, PNG, WebP, or GIF magic bytes."""
    if not isinstance(data, (bytes, bytearray)) or len(data) < 12:
        return False
    if data[:3] == b"\xff\xd8\xff":
        return True
    if data[:4] == b"\x89PNG":
        return True
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return True
    if data[:4] == b"GIF8":
        return True
    return False


def _image_ext(data: bytes) -> str:
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:4] == b"\x89PNG":
        return ".png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[:4] == b"GIF8":
        return ".gif"
    return ".img"


def _referer_for_host(host: str) -> str:
    h = str(host or "").strip().lower().rstrip(".")
    if h == "gtimg.cn" or h.endswith(".gtimg.cn") or h == "qq.com" or h.endswith(".qq.com"):
        return "https://y.qq.com/"
    if h == "126.net" or h.endswith(".126.net") or h == "163.com" or h.endswith(".163.com"):
        return "https://music.163.com/"
    if h == "kuwo.cn" or h.endswith(".kuwo.cn"):
        return "https://www.kuwo.cn/"
    return ""


def _cover_cache_dir() -> Path:
    return _settings.app_dir() / "cover_cache"


def _url_cache_dir() -> Path:
    return _cover_cache_dir() / "url_map"


def inspect_image_info(data: bytes) -> tuple[str, int, int]:
    """Return ``(mime, width, height)`` for PNG, JPEG, WebP, or GIF bytes; ``('', 0, 0)`` if invalid.

    Pure-Python header inspection; never raises.
    """
    try:
        if not isinstance(data, (bytes, bytearray, memoryview)):
            return "", 0, 0
        raw = bytes(data)
        n = len(raw)
        if n < 12:
            return "", 0, 0

        if raw.startswith(b"\x89PNG\r\n\x1a\n") and n >= 24 and raw[12:16] == b"IHDR":
            w, h = struct.unpack(">II", raw[16:24])
            return "image/png", int(w), int(h)

        if raw.startswith(b"\xff\xd8"):
            pos = 2
            while pos + 9 < n:
                if raw[pos] != 0xFF:
                    pos += 1
                    continue
                while pos < n and raw[pos] == 0xFF:
                    pos += 1
                if pos >= n:
                    break
                marker = raw[pos]
                pos += 1
                if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                    continue
                if pos + 2 > n:
                    break
                seg_len = struct.unpack(">H", raw[pos : pos + 2])[0]
                if seg_len < 2 or pos + seg_len > n:
                    break
                if marker in (
                    0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                    0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
                ):
                    if pos + 7 <= n:
                        h, w = struct.unpack(">HH", raw[pos + 3 : pos + 7])
                        return "image/jpeg", int(w), int(h)
                pos += seg_len
            return "image/jpeg", 0, 0

        if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
            if n >= 30 and raw[12:16] == b"VP8X":
                w = 1 + int.from_bytes(raw[24:27], "little")
                h = 1 + int.from_bytes(raw[27:30], "little")
                return "image/webp", w, h
            if n >= 30 and raw[12:16] == b"VP8 " and raw[23:26] == b"\x9d\x01\x2a":
                w = struct.unpack("<H", raw[26:28])[0] & 0x3FFF
                h = struct.unpack("<H", raw[28:30])[0] & 0x3FFF
                return "image/webp", w, h
            if n >= 25 and raw[12:16] == b"VP8L" and raw[20] == 0x2F:
                bits = struct.unpack("<I", raw[21:25])[0]
                w = (bits & 0x3FFF) + 1
                h = ((bits >> 14) & 0x3FFF) + 1
                return "image/webp", w, h
            return "image/webp", 0, 0

        if raw[:6] in (b"GIF87a", b"GIF89a"):
            w, h = struct.unpack("<HH", raw[6:10])
            return "image/gif", int(w), int(h)

        return "", 0, 0
    except Exception:
        return "", 0, 0


def normalize_lrc_lyrics(text: str | None) -> str:
    """Normalize synced/plain ``.lrc`` lyrics text to clean LF-separated UTF-8 text.

    Strips BOM, unescapes HTML entities returned by music APIs, normalizes line endings,
    and enforces a safe 256 KiB character cap. Never raises.
    """
    try:
        if not text:
            return ""
        raw = str(text)
        if raw.startswith("\ufeff"):
            raw = raw.lstrip("\ufeff")
        if "&" in raw and ";" in raw:
            raw = unescape(raw)
        raw = raw.replace("\r\n", "\n").replace("\r", "\n")
        if len(raw) > _MAX_LRC_CHARS:
            raw = raw[:_MAX_LRC_CHARS]
        lines = [ln.rstrip() for ln in raw.split("\n")]
        while lines and not lines[0].strip():
            lines.pop(0)
        while lines and not lines[-1].strip():
            lines.pop()
        return "\n".join(lines)
    except Exception:
        return ""


def clear_cover_cache() -> None:
    """Clear in-memory cover bytes, resolved cover URL, and LRC caches."""
    with _COVER_RAM_LOCK:
        _COVER_RAM.clear()
    with _URL_RAM_LOCK:
        _URL_RAM.clear()
    with _FAST_URL_RAM_LOCK:
        _FAST_URL_RAM.clear()
    with _DEAD_URL_LOCK:
        _DEAD_COVER_URLS.clear()
    with _LRC_RAM_LOCK:
        _LRC_RAM.clear()


def _is_dead_cover_url(url: str) -> bool:
    now = time.monotonic()
    with _DEAD_URL_LOCK:
        exp = _DEAD_COVER_URLS.get(url)
        if exp is None:
            return False
        if exp <= now:
            _DEAD_COVER_URLS.pop(url, None)
            return False
        _DEAD_COVER_URLS.move_to_end(url)
        return True


def _mark_dead_cover_url(url: str) -> None:
    if not url:
        return
    with _DEAD_URL_LOCK:
        _DEAD_COVER_URLS[url] = time.monotonic() + _DEAD_URL_TTL_S
        _DEAD_COVER_URLS.move_to_end(url)
        while len(_DEAD_COVER_URLS) > _DEAD_URL_MAX:
            _DEAD_COVER_URLS.popitem(last=False)


def _ram_cover_get(key: str) -> bytes | None:
    with _COVER_RAM_LOCK:
        val = _COVER_RAM.get(key)
        if val is None:
            return None
        _COVER_RAM.move_to_end(key)
        return val


def _ram_cover_put(key: str, data: bytes) -> None:
    with _COVER_RAM_LOCK:
        _COVER_RAM[key] = data
        _COVER_RAM.move_to_end(key)
        while len(_COVER_RAM) > _RAM_COVER_MAX:
            _COVER_RAM.popitem(last=False)


def _disk_cover_read(url_hash: str) -> bytes | None:
    try:
        root = _cover_cache_dir()
        if not root.is_dir():
            return None
        for ext in (".jpg", ".png", ".webp", ".gif", ".img"):
            p = root / f"{url_hash}{ext}"
            if p.is_file() and not p.is_symlink():
                size = p.stat().st_size
                if 12 <= size <= MAX_COVER_BYTES:
                    raw = p.read_bytes()
                    if is_valid_image_bytes(raw):
                        return raw
    except OSError:
        return None
    return None


def _atomic_write_cache_file(target: Path, payload: bytes) -> bool:
    """Atomically write *payload* via a same-directory owned temp file + flush + fsync + os.replace."""
    if not payload:
        return False
    fd = -1
    tmp_path: Path | None = None
    committed = False
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, raw_tmp = tempfile.mkstemp(
            prefix=f".{target.name}.",
            suffix=".tmp",
            dir=str(target.parent),
        )
        tmp_path = Path(raw_tmp)
        with os.fdopen(fd, "wb") as fh:
            fd = -1
            fh.write(payload)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError as exc:
                if exc.errno not in (
                    errno.EINVAL,
                    getattr(errno, "ENOTSUP", errno.EINVAL),
                    getattr(errno, "EOPNOTSUPP", errno.EINVAL),
                ):
                    raise
        durable._replace(
            tmp_path,
            target,
            retries=durable.BACKGROUND_RETRIES,
            max_wait=durable.BACKGROUND_MAX_WAIT,
        )
        committed = True
        return True
    except OSError:
        return False
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if not committed and tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _disk_cover_write(url_hash: str, data: bytes) -> None:
    if not is_valid_image_bytes(data) or len(data) > MAX_COVER_BYTES:
        return
    try:
        root = _cover_cache_dir()
        target = root / f"{url_hash}{_image_ext(data)}"
        if _atomic_write_cache_file(target, bytes(data)):
            _maybe_prune_disk_cache(root)
    except OSError:
        pass


def _maybe_prune_disk_cache(root: Path) -> None:
    try:
        entries = [p for p in root.iterdir() if p.is_file() and not p.name.startswith(".")]
        if len(entries) <= _DISK_CACHE_MAX_FILES:
            return
        entries.sort(key=lambda p: p.stat().st_mtime)
        for old in entries[: len(entries) - (_DISK_CACHE_MAX_FILES // 2)]:
            try:
                old.unlink(missing_ok=True)
            except OSError:
                pass
    except OSError:
        pass


def _parse_local_proxy(proxy: str | None) -> dict | None:
    """Parse an explicit local loopback HTTP proxy (never remote-DNS/SOCKS)."""
    if not proxy or not isinstance(proxy, str):
        return None
    text = proxy.strip()
    if not text or len(text) > 2048 or "\\" in text or any(ord(c) <= 32 or ord(c) == 127 for c in text):
        return None
    try:
        p = urlsplit(text)
        if p.scheme.lower() != "http" or not p.hostname:
            return None
        port = p.port or 80
        if not 1 <= port <= 65535:
            return None
        addr = ipaddress.ip_address(p.hostname)
        if not addr.is_loopback:
            return None
        auth = None
        if p.username is not None:
            u = unquote(p.username, errors="strict")
            pw = unquote(p.password or "", errors="strict")
            auth = "Basic " + base64.b64encode(f"{u}:{pw}".encode("utf-8")).decode("ascii")
        family = socket.AF_INET6 if addr.version == 6 else socket.AF_INET
        sockaddr = (str(addr), port, 0, 0) if family == socket.AF_INET6 else (str(addr), port)
        return {"family": family, "sockaddr": sockaddr, "auth": auth}
    except (ValueError, UnicodeError):
        return None


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection pinned to pre-validated public numeric IP addresses."""

    def __init__(self, host: str, port: int, addresses: tuple, deadline: float, proxy_info: dict | None = None):
        rem = max(0.05, deadline - time.monotonic())
        super().__init__(host, port, timeout=rem)
        self._addresses = addresses
        self._deadline = deadline
        self._proxy_info = proxy_info

    def connect(self) -> None:
        last_err: Exception | None = None
        endpoints = (
            [(self._proxy_info["family"], socket.SOCK_STREAM, socket.IPPROTO_TCP, self._proxy_info["sockaddr"])]
            if self._proxy_info
            else list(self._addresses)
        )
        for family, kind, proto, sockaddr in endpoints:
            rem = self._deadline - time.monotonic()
            if rem <= 0.05:
                raise TimeoutError("cover fetch deadline exceeded")
            sock = None
            try:
                sock = socket.socket(family, kind, proto)
                sock.settimeout(min(rem, 3.0))
                sock.connect(sockaddr)
                self.sock = sock
                return
            except OSError as exc:
                last_err = exc
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
        raise last_err or OSError("failed to connect to pinned HTTP address")


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection pinned to pre-validated public numeric IPs with original SNI."""

    def __init__(self, host: str, port: int, addresses: tuple, deadline: float, proxy_info: dict | None = None):
        rem = max(0.05, deadline - time.monotonic())
        super().__init__(host, port, timeout=rem, context=ssl.create_default_context())
        self._addresses = addresses
        self._deadline = deadline
        self._proxy_info = proxy_info

    def connect(self) -> None:
        last_err: Exception | None = None
        if self._proxy_info:
            for _fam, _kind, _proto, dest_addr in self._addresses:
                rem = self._deadline - time.monotonic()
                if rem <= 0.05:
                    raise TimeoutError("cover fetch deadline exceeded")
                sock = None
                try:
                    tunnel_headers = {}
                    if self._proxy_info["auth"]:
                        tunnel_headers["Proxy-Authorization"] = self._proxy_info["auth"]
                    self.set_tunnel(dest_addr[0], self.port, headers=tunnel_headers)
                    sock = socket.socket(self._proxy_info["family"], socket.SOCK_STREAM, socket.IPPROTO_TCP)
                    sock.settimeout(min(rem, 3.0))
                    sock.connect(self._proxy_info["sockaddr"])
                    self.sock = sock
                    self._tunnel()
                    self.sock = self._context.wrap_socket(self.sock, server_hostname=self.host)
                    return
                except (OSError, http.client.HTTPException) as exc:
                    last_err = exc
                    self.close()
                    if sock is not None:
                        try:
                            sock.close()
                        except OSError:
                            pass
            raise last_err or OSError("failed to connect via proxy")

        for family, kind, proto, sockaddr in self._addresses:
            rem = self._deadline - time.monotonic()
            if rem <= 0.05:
                raise TimeoutError("cover fetch deadline exceeded")
            sock = None
            try:
                sock = socket.socket(family, kind, proto)
                sock.settimeout(min(rem, 3.0))
                sock.connect(sockaddr)
                self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
                return
            except (OSError, ssl.SSLError) as exc:
                last_err = exc
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
        raise last_err or OSError("failed to connect to pinned HTTPS address")


def _pinned_request(
    url: str,
    *,
    method: str = "GET",
    body: bytes | None = None,
    content_type: str = "",
    accept: str = "*/*",
    accept_encoding: str = "identity",
    referer: str | None = None,
    cookie_header: str = "",
    max_bytes: int = MAX_COVER_BYTES,
    timeout: float = 4.5,
    proxy: str | None = None,
) -> tuple[int, bytes, str]:
    """Execute a DNS-pinned, redirect-validated HTTP(S) request.

    Returns ``(status_code, body_bytes, final_url)``. Returns ``(0, b"", url)`` on error.
    """
    deadline = time.monotonic() + max(0.2, min(float(timeout or 4.5), 15.0))
    proxy_info = _parse_local_proxy(proxy)
    current_url = str(url or "").strip()

    for _hop in range(_MAX_REDIRECTS + 1):
        if time.monotonic() >= deadline - 0.05:
            return 0, b"", current_url
        try:
            validated = validate_public_http_url(current_url, resolve_dns=False)
        except PublicHTTPURLError:
            return 0, b"", current_url

        parsed = urlsplit(validated)
        scheme = parsed.scheme.lower()
        host = parsed.hostname or ""
        port = parsed.port or (443 if scheme == "https" else 80)

        try:
            addresses = resolve_public_addresses(host, port, deadline=deadline)
        except PublicHTTPURLError:
            return 0, b"", current_url

        path_and_query = parsed.path or "/"
        if parsed.query:
            path_and_query = f"{path_and_query}?{parsed.query}"

        default_port = 443 if scheme == "https" else 80
        host_header = f"[{host}]" if ":" in host else host
        if port != default_port:
            host_header = f"{host_header}:{port}"

        req_headers = {
            "Host": host_header,
            "User-Agent": _USER_AGENT,
            "Accept": accept,
            "Accept-Encoding": accept_encoding,
            "Connection": "close",
        }
        eff_referer = _referer_for_host(host) if referer is None else referer
        if eff_referer:
            req_headers["Referer"] = eff_referer
        if body is not None and content_type:
            req_headers["Content-Type"] = content_type

        request_target = path_and_query
        if proxy_info and scheme == "http":
            # Pin numeric IP in absolute-form proxy target to avoid remote DNS rebinding
            dest_ip = addresses[0][3][0]
            dest_auth = f"[{dest_ip}]" if ":" in dest_ip else dest_ip
            if port != 80:
                dest_auth = f"{dest_auth}:{port}"
            request_target = f"http://{dest_auth}{path_and_query}"
            if proxy_info["auth"]:
                req_headers["Proxy-Authorization"] = proxy_info["auth"]

        conn: http.client.HTTPConnection | None = None
        try:
            if scheme == "https":
                conn = _PinnedHTTPSConnection(host, port, addresses, deadline, proxy_info=proxy_info)
            else:
                conn = _PinnedHTTPConnection(host, port, addresses, deadline, proxy_info=proxy_info)

            conn.request(method, request_target, body=body, headers=req_headers)
            resp = conn.getresponse()
            status = int(resp.status)

            if status in (301, 302, 303, 307, 308):
                loc = (resp.getheader("Location") or "").strip()
                if not loc:
                    return status, b"", current_url
                next_url = urljoin(validated, loc)
                # Reject HTTPS -> HTTP downgrade
                if scheme == "https" and urlsplit(next_url).scheme.lower() == "http":
                    return 0, b"", current_url
                current_url = next_url
                if status == 303:
                    method = "GET"
                    body = None
                continue

            if status != 200:
                return status, b"", current_url

            cl_raw = resp.getheader("Content-Length")
            if cl_raw is not None:
                try:
                    if int(cl_raw.strip()) > max_bytes:
                        return 0, b"", current_url
                except ValueError:
                    pass

            chunks: list[bytes] = []
            total = 0
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0.02:
                    return 0, b"", current_url
                if conn.sock is not None:
                    try:
                        conn.sock.settimeout(min(rem, 3.0))
                    except OSError:
                        pass
                chunk = resp.read(min(_CHUNK_BYTES, max_bytes - total + 1))
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    return 0, b"", current_url
                chunks.append(chunk)

            raw = b"".join(chunks)
            enc = (resp.getheader("Content-Encoding") or "").strip().lower()
            if enc == "gzip":
                try:
                    raw = zlib.decompress(raw, 16 + zlib.MAX_WBITS, max_bytes + 1)
                    if len(raw) > max_bytes:
                        return 0, b"", current_url
                except zlib.error:
                    return 0, b"", current_url
            elif enc == "deflate":
                try:
                    raw = zlib.decompress(raw, zlib.MAX_WBITS, max_bytes + 1)
                except zlib.error:
                    try:
                        raw = zlib.decompress(raw, -zlib.MAX_WBITS, max_bytes + 1)
                    except zlib.error:
                        return 0, b"", current_url
                if len(raw) > max_bytes:
                    return 0, b"", current_url
            return status, raw, current_url
        except Exception:
            return 0, b"", current_url
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    return 0, b"", current_url


def is_stale_duplicate_chart_cover(url: str) -> bool:
    """Return True when *url* matches a known stale, broken, or duplicate chart placeholder cover.

    Filters legacy QQ ``T003R...`` static toplist banners (including cropped CJK text tiles),
    QQ ``iphone_order_channel/toplist`` banners, empty/all-zero album MIDs, NetEase default
    blank vinyl placeholders, and generic broken/default placeholder filenames. Never raises.
    """
    try:
        text = str(url or "").strip()
        if not text:
            return False
        if text.startswith("//"):
            text = "https:" + text
        parsed = urlsplit(text)
        host = (parsed.hostname or "").lower().rstrip(".")
        path = parsed.path or ""
        path_lower = path.lower()
        basename = path_lower.rsplit("/", 1)[-1]

        if basename in _STALE_BROKEN_BASENAMES:
            return True
        if any(tok in basename for tok in _STALE_COVER_BASENAME_TOKENS):
            return True

        if host == "y.gtimg.cn" or host.endswith(".gtimg.cn") or host == "y.qq.com" or host.endswith(".qq.com"):
            if _QQ_CHART_BANNER_RE.search(path):
                return True
            if any(mid in path for mid in _STALE_QQ_CHART_MIDS):
                return True
            if "iphone_order_channel/toplist" in path_lower:
                return True
            if "music/common/upload/" in path_lower and "toplist" in path_lower:
                return True
            if "mediastyle/" in path_lower and any(
                tok in path_lower for tok in ("album_300", "player_cover", "default", "no_pic")
            ):
                return True
            if _QQ_EMPTY_MID_RE.search(path):
                return True

        if host == "music.126.net" or host.endswith(".music.126.net"):
            if "/style/web2/img/default/" in path_lower:
                return True
            if basename in ("0.jpg", "0.png", "0.webp"):
                return True
            if any(pid in path for pid in _STALE_NETEASE_PLACEHOLDER_IDS):
                return True

        if host == "kuwo.cn" or host.endswith(".kuwo.cn") or host.endswith(".kugou.com"):
            if basename in ("0.jpg", "0.png", "default.jpg", "default.png"):
                return True
            if "/starheads/default" in path_lower:
                return True

        return False
    except Exception:
        return False


def _dedup_url_tuple(*candidates: str) -> tuple[str, ...]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in candidates:
        u = str(raw or "").strip()
        if u and u not in seen:
            seen.add(u)
            out.append(u)
    return tuple(out)


def upgrade_artwork_url_hd(url: str, *, prefer_size: int = 500) -> tuple[str, ...]:
    """Return an ordered ``(hd_url, fallback_url)`` candidate tuple for HD artwork fetching.

    Upgrades:
    - QQ Music ``y.gtimg.cn`` / ``y.qq.com``: ``R300x300`` -> ``R500x500`` / ``R800x800``
    - NetEase ``*.music.126.net``: ``?param=500y500`` (or larger when ``prefer_size > 500``)
    - iTunes ``*.mzstatic.com``: ``600x600bb`` (or larger when ``prefer_size > 600``)
    - Deezer ``*.dzcdn.net``: ``500x500`` / ``1000x1000``

    Rejects private/non-public URLs and known stale/duplicate chart cover URLs by returning ``()``.
    Never raises.
    """
    try:
        text = str(url or "").strip()
        if not text:
            return ()
        if text.startswith("//"):
            text = "https:" + text
        try:
            validated = validate_public_http_url(text, resolve_dns=False)
        except PublicHTTPURLError:
            return ()
        if is_stale_duplicate_chart_cover(validated):
            return ()

        try:
            target = max(200, min(int(prefer_size), 1200))
        except (TypeError, ValueError):
            target = 500

        parsed = urlsplit(validated)
        host = (parsed.hostname or "").lower().rstrip(".")
        path = parsed.path or ""
        query = parsed.query or ""

        if host == "y.gtimg.cn" or host.endswith(".gtimg.cn") or host == "y.qq.com":
            normalized_orig = urlunsplit(("https", parsed.netloc, path, query, ""))
            match = _QQ_ANY_COVER_SIZE_RE.search(path)
            if not match:
                return (normalized_orig,)
            prefix = match.group(1)
            orig_dim = min(int(match.group(2)), int(match.group(3)))
            qq_target = 800 if target >= 800 else 500
            hd_dim = max(orig_dim, qq_target)
            hd_path = _QQ_ANY_COVER_SIZE_RE.sub(
                f"{prefix}R{hd_dim}x{hd_dim}M000",
                path,
                count=1,
            )
            hd_url = urlunsplit(("https", parsed.netloc, hd_path, query, ""))
            if hd_dim >= 800:
                fb_path = _QQ_ANY_COVER_SIZE_RE.sub(f"{prefix}R500x500M000", path, count=1)
                fallback_url = urlunsplit(("https", parsed.netloc, fb_path, query, ""))
            elif orig_dim < 500:
                fallback_url = normalized_orig
            else:
                fb_path = _QQ_ANY_COVER_SIZE_RE.sub(f"{prefix}R300x300M000", path, count=1)
                fallback_url = urlunsplit(("https", parsed.netloc, fb_path, query, ""))
            return _dedup_url_tuple(hd_url, fallback_url)

        if host == "music.126.net" or host.endswith(".music.126.net"):
            full = urlunsplit(("https", parsed.netloc, path, query, ""))
            ne_target = max(500, min(target, 1000))
            match = _NETEASE_PARAM_SIZE_RE.search(full)
            if match:
                orig_dim = min(int(match.group(2)), int(match.group(3)))
                hd_dim = max(orig_dim, ne_target)
                hd_url = _NETEASE_PARAM_SIZE_RE.sub(
                    rf"\1param={hd_dim}y{hd_dim}",
                    full,
                    count=1,
                )
                if hd_url != full:
                    return _dedup_url_tuple(hd_url, full)
                bare_query = "&".join(
                    part for part in query.split("&") if part and not part.lower().startswith("param=")
                )
                bare_url = urlunsplit(("https", parsed.netloc, path, bare_query, ""))
                return _dedup_url_tuple(hd_url, bare_url)
            sep = "&" if query else "?"
            hd_url = f"{full}{sep}param={ne_target}y{ne_target}"
            return _dedup_url_tuple(hd_url, full)

        if host == "mzstatic.com" or host.endswith(".mzstatic.com"):
            normalized_orig = urlunsplit(("https", parsed.netloc, path, query, ""))
            match = _ITUNES_SIZE_DIM_RE.search(path)
            if not match:
                return (normalized_orig,)
            orig_dim = min(int(match.group(1)), int(match.group(2)))
            ext = match.group(3)
            it_target = 600 if target <= 600 else min(target, 1200)
            hd_dim = max(orig_dim, it_target)
            hd_path = _ITUNES_SIZE_DIM_RE.sub(f"/{hd_dim}x{hd_dim}bb{ext}", path, count=1)
            hd_url = urlunsplit(("https", parsed.netloc, hd_path, query, ""))
            if hd_dim > 600:
                fb_path = _ITUNES_SIZE_DIM_RE.sub(f"/600x600bb{ext}", path, count=1)
                fallback_url = urlunsplit(("https", parsed.netloc, fb_path, query, ""))
            else:
                fallback_url = normalized_orig
            return _dedup_url_tuple(hd_url, fallback_url)

        if host == "dzcdn.net" or host.endswith(".dzcdn.net"):
            normalized_orig = urlunsplit(("https", parsed.netloc, path, query, ""))
            match = _DEEZER_SIZE_RE.search(path)
            if not match:
                return (normalized_orig,)
            orig_dim = min(int(match.group(1)), int(match.group(2)))
            tail = match.group(3)
            dz_target = 1000 if target >= 800 else 500
            hd_dim = max(orig_dim, dz_target)
            hd_path = _DEEZER_SIZE_RE.sub(f"/{hd_dim}x{hd_dim}-{tail}", path, count=1)
            hd_url = urlunsplit(("https", parsed.netloc, hd_path, query, ""))
            if hd_dim >= 1000:
                fb_path = _DEEZER_SIZE_RE.sub(f"/500x500-{tail}", path, count=1)
                fallback_url = urlunsplit(("https", parsed.netloc, fb_path, query, ""))
            else:
                fallback_url = normalized_orig
            return _dedup_url_tuple(hd_url, fallback_url)

        if host == "coverartarchive.org" or host.endswith(".coverartarchive.org") or host.endswith(".archive.org"):
            https_url = urlunsplit(("https", parsed.netloc, path, query, ""))
            return _dedup_url_tuple(https_url, validated)

        return (validated,)
    except Exception:
        return ()


def extract_dominant_ambient_rgb(image_or_bytes) -> tuple[int, int, int]:
    """Extract a dominant ambient ``(r, g, b)`` color tuple from a ``QImage``, ``QPixmap``, or image bytes.

    Downsamples to at most 24×24 RGBA for sub-millisecond extraction and prioritizes chromatic
    mid-tones suitable for Hero Carousel ambient gradients while remaining safe on grayscale,
    fully transparent, empty, or corrupt inputs. Never raises.
    """
    try:
        if image_or_bytes is None:
            return _DEFAULT_AMBIENT_RGB

        from PySide6.QtCore import Qt
        from PySide6.QtGui import QImage

        img = None
        if isinstance(image_or_bytes, QImage):
            img = image_or_bytes
        elif hasattr(image_or_bytes, "toImage") and callable(image_or_bytes.toImage):
            img = image_or_bytes.toImage()
        elif isinstance(image_or_bytes, (bytes, bytearray, memoryview)):
            raw = bytes(image_or_bytes)
            if len(raw) < 12:
                return _DEFAULT_AMBIENT_RGB
            loaded = QImage()
            if not loaded.loadFromData(raw):
                return _DEFAULT_AMBIENT_RGB
            img = loaded
        else:
            return _DEFAULT_AMBIENT_RGB

        if img is None or img.isNull() or img.width() <= 0 or img.height() <= 0:
            return _DEFAULT_AMBIENT_RGB

        sw = min(24, img.width())
        sh = min(24, img.height())
        if img.width() > 24 or img.height() > 24:
            small = img.scaled(
                sw,
                sh,
                Qt.AspectRatioMode.IgnoreAspectRatio,
                Qt.TransformationMode.FastTransformation,
            )
        else:
            small = img
        if small.format() != QImage.Format.Format_RGBA8888:
            small = small.convertToFormat(QImage.Format.Format_RGBA8888)
        if small.isNull():
            return _DEFAULT_AMBIENT_RGB

        w = small.width()
        h = small.height()
        bpl = small.bytesPerLine()
        buf = small.constBits().tobytes()
        if len(buf) < bpl * h:
            return _DEFAULT_AMBIENT_RGB

        buckets: dict[tuple[int, int, int], list[float]] = {}
        color_pixels = 0
        visible_pixels = 0
        all_w = 0.0
        all_r = 0.0
        all_g = 0.0
        all_b = 0.0

        for y in range(h):
            row_off = y * bpl
            for x in range(w):
                off = row_off + (x << 2)
                r = buf[off]
                g = buf[off + 1]
                b = buf[off + 2]
                a = buf[off + 3]
                if a < 32:
                    continue
                visible_pixels += 1
                wa = a / 255.0
                all_w += wa
                all_r += r * wa
                all_g += g * wa
                all_b += b * wa

                max_c = r if (r >= g and r >= b) else (g if g >= b else b)
                min_c = r if (r <= g and r <= b) else (g if g <= b else b)
                chroma = max_c - min_c
                lum = (max_c + min_c) / 510.0
                if chroma >= 20 and 0.06 <= lum <= 0.94:
                    color_pixels += 1
                    weight = wa * (1.0 + 3.0 * (chroma / 255.0)) * (1.0 - 0.65 * abs(lum - 0.48))
                    key = (r >> 5, g >> 5, b >> 5)
                    slot = buckets.get(key)
                    if slot is None:
                        buckets[key] = [weight, r * weight, g * weight, b * weight]
                    else:
                        slot[0] += weight
                        slot[1] += r * weight
                        slot[2] += g * weight
                        slot[3] += b * weight

        if visible_pixels == 0 or all_w <= 0.0:
            return _DEFAULT_AMBIENT_RGB

        if buckets and (color_pixels * 25 >= visible_pixels):
            best = max(buckets.values(), key=lambda item: item[0])
            bw = best[0]
            if bw > 0.0:
                return (
                    max(0, min(255, int(round(best[1] / bw)))),
                    max(0, min(255, int(round(best[2] / bw)))),
                    max(0, min(255, int(round(best[3] / bw)))),
                )

        return (
            max(0, min(255, int(round(all_r / all_w)))),
            max(0, min(255, int(round(all_g / all_w)))),
            max(0, min(255, int(round(all_b / all_w)))),
        )
    except Exception:
        return _DEFAULT_AMBIENT_RGB


def upgrade_cover_url(url: str) -> str:
    """Normalize and upgrade cover resolution for QQ / NetEase / iTunes CDNs."""
    text = str(url or "").strip()
    if not text:
        return ""
    if text.startswith("//"):
        text = "https:" + text
    try:
        validated = validate_public_http_url(text, resolve_dns=False)
    except PublicHTTPURLError:
        return ""
    parsed = urlsplit(validated)
    host = (parsed.hostname or "").lower()
    scheme = parsed.scheme.lower()
    path = parsed.path or ""
    query = parsed.query or ""

    if host == "y.gtimg.cn" or host.endswith(".gtimg.cn"):
        scheme = "https"
        def _up_qq(match: re.Match) -> str:
            w, h = int(match.group(1)), int(match.group(2))
            if w < 500 or h < 500:
                return "T002R500x500M000"
            return match.group(0)
        path = _QQ_COVER_SIZE_RE.sub(_up_qq, path)
        return urlunsplit((scheme, parsed.netloc, path, query, ""))

    if host.endswith(".music.126.net") or host == "music.126.net":
        scheme = "https"
        full = urlunsplit((scheme, parsed.netloc, path, query, ""))
        if _NETEASE_PARAM_RE.search(full):
            return _NETEASE_PARAM_RE.sub(r"\1param=500y500", full)
        sep = "&" if query else "?"
        return f"{full}{sep}param=500y500"

    if host.endswith(".mzstatic.com") or host == "mzstatic.com":
        scheme = "https"
        path = _ITUNES_SIZE_RE.sub(r"/600x600bb\1", path)
        return urlunsplit((scheme, parsed.netloc, path, query, ""))

    if host.endswith(".dzcdn.net") or host == "dzcdn.net":
        scheme = "https"
        def _up_dz(match: re.Match) -> str:
            w, h = int(match.group(1)), int(match.group(2))
            if w < 500 or h < 500:
                return f"/500x500-{match.group(3)}"
            return match.group(0)
        path = _DEEZER_SIZE_RE.sub(_up_dz, path)
        return urlunsplit((scheme, parsed.netloc, path, query, ""))

    if host == "coverartarchive.org" or host.endswith(".coverartarchive.org") or host.endswith(".archive.org"):
        return urlunsplit(("https", parsed.netloc, path, query, ""))

    if host == "kuwo.cn" or host.endswith(".kuwo.cn"):
        upgraded_path = _KUWO_SIZE_SEG_RE.sub(r"\g<1>500/", path, count=1)
        return urlunsplit(("https", parsed.netloc, upgraded_path, query, ""))

    return validated


def _validate_public_https_cover_url(url: str) -> str:
    """Validate and normalize a public HTTPS-only cover URL; returns '' on rejection."""
    upgraded = upgrade_cover_url(url)
    if not upgraded:
        return ""
    try:
        validated = validate_public_http_url(upgraded, resolve_dns=False)
    except PublicHTTPURLError:
        return ""
    if urlsplit(validated).scheme.lower() != "https":
        return ""
    return validated


def _fetch_single_cover_bytes(url: str, *, timeout: float = 4.5, proxy: str | None = None) -> bytes:
    """Fetch binary cover bytes from a single public HTTP(S) URL with magic-byte check & atomic disk cache."""
    try:
        text = str(url or "").strip()
        if text.startswith("//"):
            text = "https:" + text
        try:
            validated = validate_public_http_url(text, resolve_dns=False)
        except PublicHTTPURLError:
            return b""

        url_hash = hashlib.sha256(validated.encode("utf-8")).hexdigest()[:32]

        cached = _ram_cover_get(url_hash)
        if cached is not None:
            return cached

        disk_bytes = _disk_cover_read(url_hash)
        if disk_bytes is not None:
            _ram_cover_put(url_hash, disk_bytes)
            return disk_bytes

        status, body, _final = _pinned_request(
            validated,
            method="GET",
            accept="image/webp,image/jpeg,image/png,image/gif,image/*;q=0.8,*/*;q=0.5",
            accept_encoding="identity",
            max_bytes=MAX_COVER_BYTES,
            timeout=timeout,
            proxy=proxy,
        )
        if status != 200 or not is_valid_image_bytes(body):
            return b""

        _ram_cover_put(url_hash, body)
        _disk_cover_write(url_hash, body)
        return body
    except Exception:
        return b""


def fetch_cover_bytes(
    url: str,
    *,
    title: str = "",
    artist: str = "",
    album: str = "",
    source: str = "",
    rid: str = "",
    timeout: float = 4.5,
    proxy: str | None = None,
) -> bytes:
    """Fetch binary album cover bytes via DNS-pinned public HTTP(S) with disk+RAM cache.

    Validates public URL, verifies JPEG/PNG/WebP/GIF magic bytes, caps body at 2.5 MB,
    and atomically caches valid images under ``app_dir() / 'cover_cache'``. When track
    metadata (*title* / *artist* / *album* / *rid*) is supplied and *url* is missing or
    returns 403/404/dead-link, automatically falls back to keyless iTunes (600x600bb) /
    Deezer / Cover Art Archive HTTPS covers. Never raises.
    """
    raw = _fetch_single_cover_bytes(url, timeout=timeout, proxy=proxy)
    if raw or not (str(title or "").strip() or str(album or "").strip() or str(rid or "").strip()):
        return raw
    fb_bytes, _fb_url = fetch_track_cover_bytes(
        "",
        title=title,
        artist=artist,
        album=album,
        source=source,
        rid=rid,
        timeout=timeout,
        proxy=proxy,
        failed_url=url,
    )
    return fb_bytes


def _fetch_json_pinned(
    url: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
    referer: str | None = None,
    timeout: float = 3.0,
    proxy: str | None = None,
) -> dict | list | None:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8") if payload is not None else None
    status, raw, _final = _pinned_request(
        url,
        method=method,
        body=body,
        content_type="application/json; charset=utf-8" if body is not None else "",
        accept="application/json, text/plain, */*",
        accept_encoding="gzip, deflate",
        referer=referer,
        max_bytes=_MAX_JSON_BYTES,
        timeout=timeout,
        proxy=proxy,
    )
    if status != 200 or not raw:
        return None
    try:
        data = json.loads(raw.decode("utf-8-sig", errors="replace"))
        return data if isinstance(data, (dict, list)) else None
    except ValueError:
        return None


def _qq_cover_by_songmid(rid: str, *, timeout: float, proxy: str | None = None) -> str:
    if not _QQ_MID_RE.fullmatch(rid):
        return ""
    payload = {
        "comm": {"ct": "24", "cv": "0"},
        "songinfo": {
            "method": "get_song_detail_yqq",
            "module": "music.pf_song_detail_svr",
            "param": {"song_mid": rid},
        },
    }
    data = _fetch_json_pinned(
        "https://u.y.qq.com/cgi-bin/musicu.fcg",
        method="POST",
        payload=payload,
        referer="https://y.qq.com/",
        timeout=timeout,
        proxy=proxy,
    )
    if not isinstance(data, dict):
        return ""
    track_info = (data.get("songinfo") or {}).get("data", {}).get("track_info") or {}
    alb_mid = str((track_info.get("album") or {}).get("mid") or "").strip()
    if alb_mid and _QQ_MID_RE.fullmatch(alb_mid):
        return f"https://y.gtimg.cn/music/photo_new/T002R500x500M000{alb_mid}.jpg"
    return ""


def _qq_cover_by_search(title: str, artist: str, *, timeout: float, proxy: str | None = None) -> str:
    q = f"{title} {artist}".strip()[:120]
    if not q:
        return ""
    payload = {
        "comm": {"ct": "19", "cv": "1859", "uin": "0"},
        "req": {
            "method": "DoSearchForQQMusicDesktop",
            "module": "music.search.SearchCgiService",
            "param": {"grp": 1, "num_per_page": 3, "page_num": 1, "query": q, "search_type": 0},
        },
    }
    data = _fetch_json_pinned(
        "https://u.y.qq.com/cgi-bin/musicu.fcg",
        method="POST",
        payload=payload,
        referer="https://y.qq.com/",
        timeout=timeout,
        proxy=proxy,
    )
    if not isinstance(data, dict):
        return ""
    songs = (data.get("req") or {}).get("data", {}).get("body", {}).get("song", {}).get("list") or []
    for song in songs:
        if not isinstance(song, dict):
            continue
        alb_mid = str((song.get("album") or {}).get("mid") or "").strip()
        if alb_mid and _QQ_MID_RE.fullmatch(alb_mid):
            return f"https://y.gtimg.cn/music/photo_new/T002R500x500M000{alb_mid}.jpg"
    return ""


def _itunes_cover_by_search(
    title: str,
    artist: str,
    album: str = "",
    *,
    timeout: float,
    proxy: str | None = None,
) -> str:
    clean_title = str(title or "").strip()
    clean_artist = str(artist or "").strip()
    clean_album = str(album or "").strip()
    queries: list[tuple[str, str]] = []
    song_term = f"{clean_title} {clean_artist}".strip()[:120]
    if song_term:
        queries.append((song_term, "song"))
    album_term = f"{clean_album or clean_title} {clean_artist}".strip()[:120]
    if album_term and (clean_album or not clean_artist):
        queries.append((album_term, "album"))
    if not queries:
        return ""

    t_norm = clean_title.casefold()
    a_norm = clean_artist.casefold()
    al_norm = clean_album.casefold()
    deadline = time.monotonic() + max(0.2, float(timeout or 2.0))

    for term, entity in queries:
        rem = deadline - time.monotonic()
        if rem <= 0.12:
            break
        url = "https://itunes.apple.com/search?" + urlencode(
            {"term": term, "entity": entity, "limit": "5", "country": "HK"}
        )
        data = _fetch_json_pinned(url, method="GET", referer="", timeout=min(rem, 2.2), proxy=proxy)
        if not isinstance(data, dict):
            continue
        results = data.get("results") or []
        if not isinstance(results, list):
            continue
        best_url = ""
        best_score = -1 if entity == "song" else 0
        for item in results[:5]:
            if not isinstance(item, dict):
                continue
            art = str(
                item.get("artworkUrl600")
                or item.get("artworkUrl100")
                or item.get("artworkUrl60")
                or ""
            ).strip()
            https_art = _validate_public_https_cover_url(art)
            if not https_art:
                continue
            score = 0
            tn = str(item.get("trackName") or item.get("collectionName") or "").casefold()
            an = str(item.get("artistName") or "").casefold()
            cn = str(item.get("collectionName") or "").casefold()
            if t_norm and (t_norm in tn or tn in t_norm):
                score += 2
            if a_norm and (a_norm in an or an in a_norm):
                score += 2
            if al_norm and (al_norm in cn or cn in al_norm):
                score += 1
            if score > best_score:
                best_score = score
                best_url = https_art
        if best_url:
            return best_url
    return ""


def _deezer_cover_by_search(
    title: str,
    artist: str,
    album: str = "",
    *,
    timeout: float,
    proxy: str | None = None,
) -> str:
    """Query keyless Deezer Search API over public HTTPS for 500x500 / 1000x1000 album artwork."""
    clean_title = str(title or "").strip()
    clean_artist = str(artist or "").strip()
    clean_album = str(album or "").strip()
    term = f"{clean_title or clean_album} {clean_artist}".strip()[:120]
    if not term:
        return ""
    url = "https://api.deezer.com/search?" + urlencode({"q": term, "limit": "5"})
    data = _fetch_json_pinned(url, method="GET", referer="", timeout=timeout, proxy=proxy)
    if not isinstance(data, dict):
        return ""
    rows = data.get("data") or []
    if not isinstance(rows, list):
        return ""
    t_norm = clean_title.casefold()
    a_norm = clean_artist.casefold()
    al_norm = clean_album.casefold()
    best_url = ""
    best_score = -1
    for item in rows[:5]:
        if not isinstance(item, dict):
            continue
        alb = item.get("album") if isinstance(item.get("album"), dict) else {}
        art_obj = item.get("artist") if isinstance(item.get("artist"), dict) else {}
        raw_cov = str(
            alb.get("cover_xl")
            or alb.get("cover_big")
            or alb.get("cover_medium")
            or alb.get("cover")
            or ""
        ).strip()
        https_cov = _validate_public_https_cover_url(raw_cov)
        if not https_cov:
            continue
        score = 0
        tn = str(item.get("title") or "").casefold()
        an = str(art_obj.get("name") or "").casefold()
        cn = str(alb.get("title") or "").casefold()
        if t_norm and (t_norm in tn or tn in t_norm):
            score += 2
        if a_norm and (a_norm in an or an in a_norm):
            score += 2
        if al_norm and (al_norm in cn or cn in al_norm):
            score += 1
        if score > best_score:
            best_score = score
            best_url = https_cov
    return best_url


def _caa_cover_by_search(
    title: str,
    artist: str,
    album: str = "",
    *,
    timeout: float,
    proxy: str | None = None,
) -> str:
    """Query MusicBrainz release search to build a Cover Art Archive (CAA) 500px HTTPS front cover URL."""
    clean_title = str(title or "").strip()
    clean_artist = str(artist or "").strip()
    clean_album = str(album or "").strip()
    release_term = clean_album or clean_title
    if not release_term:
        return ""
    parts = [f'release:"{release_term[:60]}"']
    if clean_artist:
        parts.append(f'artist:"{clean_artist[:50]}"')
    mb_query = " AND ".join(parts)
    url = "https://musicbrainz.org/ws/2/release/?" + urlencode(
        {"query": mb_query, "fmt": "json", "limit": "3"}
    )
    data = _fetch_json_pinned(url, method="GET", referer="", timeout=timeout, proxy=proxy)
    if not isinstance(data, dict):
        return ""
    releases = data.get("releases") or []
    if not isinstance(releases, list):
        return ""
    for rel in releases[:3]:
        if not isinstance(rel, dict):
            continue
        mbid = str(rel.get("id") or "").strip()
        if mbid and _MBID_RE.fullmatch(mbid):
            return f"https://coverartarchive.org/release/{mbid}/front-500"
    return ""


def _netease_cover_by_search(title: str, artist: str, *, timeout: float, proxy: str | None = None) -> str:
    q = f"{title} {artist}".strip()[:120]
    if not q:
        return ""
    url = "https://music.163.com/api/cloudsearch/pc?" + urlencode({"s": q, "type": "1", "limit": "3"})
    data = _fetch_json_pinned(url, method="GET", referer="https://music.163.com/", timeout=timeout, proxy=proxy)
    if not isinstance(data, dict):
        return ""
    songs = (data.get("result") or {}).get("songs") or []
    if not isinstance(songs, list):
        return ""
    for song in songs[:3]:
        if not isinstance(song, dict):
            continue
        alb = song.get("al") or song.get("album") or {}
        pic = str(alb.get("picUrl") or "").strip() if isinstance(alb, dict) else ""
        if pic:
            upgraded = upgrade_cover_url(pic)
            if upgraded:
                return upgraded
    return ""


def _url_cache_key(source: str, rid: str, title: str, artist: str, album: str) -> tuple[str, str, str, str, str]:
    return (source, rid, title.casefold(), artist.casefold(), album.casefold())


def _url_ram_get(key: tuple[str, str, str, str, str]) -> str | None:
    now = time.monotonic()
    with _URL_RAM_LOCK:
        entry = _URL_RAM.get(key)
        if entry is None:
            return None
        expires_at, val = entry
        if expires_at <= now:
            _URL_RAM.pop(key, None)
            return None
        _URL_RAM.move_to_end(key)
        return val


def _url_ram_put(key: tuple[str, str, str, str, str], val: str) -> None:
    ttl = _URL_HIT_TTL_S if val else _URL_MISS_TTL_S
    with _URL_RAM_LOCK:
        _URL_RAM[key] = (time.monotonic() + ttl, val)
        _URL_RAM.move_to_end(key)
        while len(_URL_RAM) > _RAM_URL_MAX:
            _URL_RAM.popitem(last=False)


def _url_disk_read(key: tuple[str, str, str, str, str]) -> str | None:
    try:
        h = hashlib.sha256("|".join(key).encode("utf-8")).hexdigest()[:24]
        p = _url_cache_dir() / f"{h}.txt"
        if p.is_file() and not p.is_symlink() and p.stat().st_size <= 4096:
            text = p.read_text(encoding="utf-8", errors="ignore").strip()
            if text:
                return upgrade_cover_url(text)
    except OSError:
        return None
    return None


def _url_disk_write(key: tuple[str, str, str, str, str], url: str) -> None:
    if not url:
        return
    try:
        root = _url_cache_dir()
        h = hashlib.sha256("|".join(key).encode("utf-8")).hexdigest()[:24]
        target = root / f"{h}.txt"
        _atomic_write_cache_file(target, url.encode("utf-8"))
    except OSError:
        pass


def _normalize_source_code(source: str) -> str:
    src = str(source or "").strip().lower()
    if src in ("qing_tx", "tx"):
        return "qq"
    if src == "qing_wy":
        return "wy"
    if src == "qing_kw":
        return "kw"
    return src


def _iter_fallback_cover_candidates(
    title: str,
    artist: str = "",
    album: str = "",
    *,
    source: str = "",
    rid: str = "",
    deadline: float,
    proxy: str | None = None,
    skip_urls: set[str] | None = None,
    https_only: bool = False,
):
    """Yield deduplicated public cover URLs in priority order within *deadline*."""
    seen = set(skip_urls or ())
    clean_title = str(title or "").strip()
    clean_artist = str(artist or "").strip()
    clean_album = str(album or "").strip()
    src = _normalize_source_code(source)
    clean_rid = str(rid or "").strip()

    def _accept(raw_u: str) -> str:
        u = _validate_public_https_cover_url(raw_u) if https_only else upgrade_cover_url(raw_u)
        if not u or u in seen:
            return ""
        seen.add(u)
        return u

    if src == "qq" and clean_rid and _QQ_MID_RE.fullmatch(clean_rid):
        rem = deadline - time.monotonic()
        if rem > 0.15:
            cand = _accept(_qq_cover_by_songmid(clean_rid, timeout=min(rem, 2.0), proxy=proxy))
            if cand:
                yield cand

    if clean_title or clean_album:
        rem = deadline - time.monotonic()
        if rem > 0.15:
            cand = _accept(
                _itunes_cover_by_search(
                    clean_title or clean_album,
                    clean_artist,
                    clean_album,
                    timeout=min(rem, 2.0),
                    proxy=proxy,
                )
            )
            if cand:
                yield cand

        rem = deadline - time.monotonic()
        if rem > 0.15:
            cand = _accept(
                _deezer_cover_by_search(
                    clean_title,
                    clean_artist,
                    clean_album,
                    timeout=min(rem, 1.8),
                    proxy=proxy,
                )
            )
            if cand:
                yield cand

        rem = deadline - time.monotonic()
        if rem > 0.15 and (clean_album or clean_artist):
            cand = _accept(
                _caa_cover_by_search(
                    clean_title,
                    clean_artist,
                    clean_album,
                    timeout=min(rem, 1.6),
                    proxy=proxy,
                )
            )
            if cand:
                yield cand

    if clean_title:
        rem = deadline - time.monotonic()
        if rem > 0.15:
            cand = _accept(_netease_cover_by_search(clean_title, clean_artist, timeout=min(rem, 1.6), proxy=proxy))
            if cand:
                yield cand

        rem = deadline - time.monotonic()
        if rem > 0.15:
            cand = _accept(_qq_cover_by_search(clean_title, clean_artist, timeout=min(rem, 1.6), proxy=proxy))
            if cand:
                yield cand


def resolve_track_cover_url(
    title: str,
    artist: str = "",
    album: str = "",
    *,
    source: str = "",
    rid: str = "",
    existing_url: str = "",
    ignore_existing: bool = False,
    timeout: float = 3.5,
    proxy: str | None = None,
) -> str:
    """Resolve a high-resolution public cover URL for a music track.

    1. Upgrades and returns *existing_url* if it is a valid public HTTP(S) URL (unless *ignore_existing*).
    2. Queries QQ ``musicu.fcg`` ``track_info`` when ``source == 'qq'`` and ``rid`` is a songmid.
    3. Falls back to keyless iTunes Search API (600x600bb), Deezer Album Cover API,
       Cover Art Archive (CAA), NetEase CloudSearch, and QQ Search, with bounded RAM + atomic disk caching.
       Never raises.
    """
    try:
        skip_urls: set[str] = set()
        if existing_url and str(existing_url).strip():
            upgraded = upgrade_cover_url(existing_url)
            if upgraded and not ignore_existing:
                return upgraded
            if upgraded:
                skip_urls.add(upgraded)

        clean_title = str(title or "").strip()
        clean_artist = str(artist or "").strip()
        clean_album = str(album or "").strip()
        src = _normalize_source_code(source)
        clean_rid = str(rid or "").strip()

        if not clean_title and not clean_album and not clean_rid:
            return ""

        cache_key = _url_cache_key(src, clean_rid, clean_title, clean_artist, clean_album)
        cached = _url_ram_get(cache_key)
        if cached is not None and (not cached or cached not in skip_urls):
            return cached

        disk_hit = _url_disk_read(cache_key)
        if disk_hit and disk_hit not in skip_urls:
            _url_ram_put(cache_key, disk_hit)
            return disk_hit

        budget = max(0.3, min(float(timeout or 3.5), 12.0))
        deadline = time.monotonic() + budget
        resolved = ""
        for cand in _iter_fallback_cover_candidates(
            clean_title,
            clean_artist,
            clean_album,
            source=src,
            rid=clean_rid,
            deadline=deadline,
            proxy=proxy,
            skip_urls=skip_urls,
        ):
            resolved = cand
            break

        if resolved:
            resolved = upgrade_cover_url(resolved)

        _url_ram_put(cache_key, resolved)
        if resolved:
            _url_disk_write(cache_key, resolved)
        return resolved
    except Exception:
        return ""


def fetch_track_cover_bytes(
    url: str = "",
    *,
    title: str = "",
    artist: str = "",
    album: str = "",
    source: str = "",
    rid: str = "",
    timeout: float = 5.0,
    proxy: str | None = None,
    failed_url: str = "",
) -> tuple[bytes, str]:
    """Fetch verified cover bytes with automatic multi-source HD HTTPS fallback on missing/403/404 covers.

    Returns ``(image_bytes, effective_cover_url)`` or ``(b"", "")`` when all sources fail.
    Validates public HTTPS on all fallback URLs, verifies image magic headers, and atomically caches to disk.
    Never raises.
    """
    try:
        budget = max(0.4, min(float(timeout or 5.0), 14.0))
        deadline = time.monotonic() + budget
        skip_urls: set[str] = set()
        if failed_url:
            raw_failed = str(failed_url).strip()
            if raw_failed:
                skip_urls.add(raw_failed)
            up_failed = upgrade_cover_url(raw_failed)
            if up_failed:
                skip_urls.add(up_failed)

        raw_primary = str(url or "").strip()
        if raw_primary:
            primary = upgrade_cover_url(raw_primary) or raw_primary
            if primary not in skip_urls and not _is_dead_cover_url(primary):
                data = _fetch_single_cover_bytes(primary, timeout=min(budget * 0.55, 3.5), proxy=proxy)
                if data:
                    return data, primary
                _mark_dead_cover_url(primary)
            skip_urls.add(primary)
            skip_urls.add(raw_primary)

        clean_title = str(title or "").strip()
        clean_artist = str(artist or "").strip()
        clean_album = str(album or "").strip()
        src = _normalize_source_code(source)
        clean_rid = str(rid or "").strip()
        if not clean_title and not clean_album and not clean_rid:
            return b"", ""

        cache_key = _url_cache_key(src, clean_rid, clean_title, clean_artist, clean_album)
        cached_url = _url_ram_get(cache_key) or _url_disk_read(cache_key)
        if cached_url and cached_url not in skip_urls:
            https_cached = _validate_public_https_cover_url(cached_url)
            if https_cached:
                rem = deadline - time.monotonic()
                if rem > 0.12:
                    data = _fetch_single_cover_bytes(https_cached, timeout=min(rem, 3.0), proxy=proxy)
                    if data:
                        _url_ram_put(cache_key, https_cached)
                        return data, https_cached
                skip_urls.add(https_cached)

        for cand_url in _iter_fallback_cover_candidates(
            clean_title,
            clean_artist,
            clean_album,
            source=src,
            rid=clean_rid,
            deadline=deadline,
            proxy=proxy,
            skip_urls=skip_urls,
            https_only=True,
        ):
            rem = deadline - time.monotonic()
            if rem <= 0.12:
                break
            data = _fetch_single_cover_bytes(cand_url, timeout=min(rem, 3.2), proxy=proxy)
            if data:
                _url_ram_put(cache_key, cand_url)
                _url_disk_write(cache_key, cand_url)
                return data, cand_url
            skip_urls.add(cand_url)

        return b"", ""
    except Exception:
        return b"", ""


def _normalize_kuwo_cover_url(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    short = _KUWO_SHORT_COVER_RE.fullmatch(text)
    if short:
        text = "https://img1.kuwo.cn/star/albumcover/500/" + short.group(1)
    https_u = _validate_public_https_cover_url(text)
    if not https_u or is_stale_duplicate_chart_cover(https_u) or _is_dead_cover_url(https_u):
        return ""
    return https_u


def _kuwo_cover_by_search(title: str, artist: str, *, timeout: float, proxy: str | None = None) -> str:
    q = f"{artist} {title}".strip()[:120]
    if not q:
        return ""
    url = "https://search.kuwo.cn/r.s?" + urlencode(
        {
            "all": q,
            "ft": "music",
            "itemset": "web_2013",
            "client": "kt",
            "pn": "0",
            "rn": "3",
            "rformat": "json",
            "encoding": "utf8",
        }
    )
    data = _fetch_json_pinned(url, method="GET", referer="https://www.kuwo.cn/", timeout=timeout, proxy=proxy)
    if not isinstance(data, dict):
        return ""
    rows = data.get("abslist") or []
    if not isinstance(rows, list):
        return ""
    t_norm = str(title or "").strip().casefold()
    a_norm = str(artist or "").strip().casefold()
    best_url = ""
    best_score = -1
    for row in rows[:3]:
        if not isinstance(row, dict):
            continue
        raw_pic = str(
            row.get("web_albumpic_short")
            or row.get("albumpic")
            or row.get("pic")
            or row.get("hts_MVPIC")
            or ""
        ).strip()
        cand = _normalize_kuwo_cover_url(raw_pic)
        if not cand:
            continue
        score = 0
        sn = str(row.get("SONGNAME") or "").casefold()
        an = str(row.get("ARTIST") or "").casefold()
        if t_norm and (t_norm in sn or sn in t_norm):
            score += 2
        if a_norm and (a_norm in an or an in a_norm):
            score += 2
        if score > best_score:
            best_score = score
            best_url = cand
    return best_url


def _itunes_cover_fast(
    title: str,
    artist: str,
    album: str = "",
    *,
    timeout: float,
    proxy: str | None = None,
) -> str:
    """Fast single-hop iTunes Search API lookup (limit=3, upgrading 100x100bb -> 600x600bb)."""
    clean_title = str(title or "").strip()
    clean_artist = str(artist or "").strip()
    clean_album = str(album or "").strip()
    term = f"{clean_artist} {clean_title or clean_album}".strip()[:120]
    if not term:
        return ""
    url = "https://itunes.apple.com/search?" + urlencode({"term": term, "entity": "song", "limit": "3"})
    data = _fetch_json_pinned(url, method="GET", referer="", timeout=timeout, proxy=proxy)
    if not isinstance(data, dict):
        return ""
    results = data.get("results") or []
    if not isinstance(results, list):
        return ""
    t_norm = clean_title.casefold()
    a_norm = clean_artist.casefold()
    al_norm = clean_album.casefold()
    best_url = ""
    best_score = -1
    for item in results[:3]:
        if not isinstance(item, dict):
            continue
        raw_art = str(
            item.get("artworkUrl600")
            or item.get("artworkUrl100")
            or item.get("artworkUrl60")
            or ""
        ).strip()
        https_art = _validate_public_https_cover_url(raw_art)
        if not https_art or is_stale_duplicate_chart_cover(https_art) or _is_dead_cover_url(https_art):
            continue
        score = 0
        tn = str(item.get("trackName") or item.get("collectionName") or "").casefold()
        an = str(item.get("artistName") or "").casefold()
        cn = str(item.get("collectionName") or "").casefold()
        if t_norm and (t_norm in tn or tn in t_norm):
            score += 2
        if a_norm and (a_norm in an or an in a_norm):
            score += 2
        if al_norm and (al_norm in cn or cn in al_norm):
            score += 1
        if score > best_score:
            best_score = score
            best_url = https_art
    return best_url


def _deezer_cover_fast(
    title: str,
    artist: str,
    album: str = "",
    *,
    timeout: float,
    proxy: str | None = None,
) -> str:
    """Fast single-hop Deezer Search API lookup (limit=3, preferring cover_xl / cover_big)."""
    clean_title = str(title or "").strip()
    clean_artist = str(artist or "").strip()
    clean_album = str(album or "").strip()
    term = f"{clean_artist} {clean_title or clean_album}".strip()[:120]
    if not term:
        return ""
    url = "https://api.deezer.com/search?" + urlencode({"q": term, "limit": "3"})
    data = _fetch_json_pinned(url, method="GET", referer="", timeout=timeout, proxy=proxy)
    if not isinstance(data, dict):
        return ""
    rows = data.get("data") or []
    if not isinstance(rows, list):
        return ""
    t_norm = clean_title.casefold()
    a_norm = clean_artist.casefold()
    al_norm = clean_album.casefold()
    best_url = ""
    best_score = -1
    for item in rows[:3]:
        if not isinstance(item, dict):
            continue
        alb = item.get("album") if isinstance(item.get("album"), dict) else {}
        art_obj = item.get("artist") if isinstance(item.get("artist"), dict) else {}
        raw_cov = str(
            alb.get("cover_xl")
            or alb.get("cover_big")
            or alb.get("cover_medium")
            or alb.get("cover")
            or ""
        ).strip()
        https_cov = _validate_public_https_cover_url(raw_cov)
        if not https_cov or is_stale_duplicate_chart_cover(https_cov) or _is_dead_cover_url(https_cov):
            continue
        score = 0
        tn = str(item.get("title") or "").casefold()
        an = str(art_obj.get("name") or "").casefold()
        cn = str(alb.get("title") or "").casefold()
        if t_norm and (t_norm in tn or tn in t_norm):
            score += 2
        if a_norm and (a_norm in an or an in a_norm):
            score += 2
        if al_norm and (al_norm in cn or cn in al_norm):
            score += 1
        if score > best_score:
            best_score = score
            best_url = https_cov
    return best_url


def _fast_url_cache_key(title: str, artist: str) -> tuple[str, str]:
    norm_t = " ".join(str(title or "").split()).strip().casefold()
    norm_a = " ".join(str(artist or "").split()).strip().casefold()
    return (norm_t, norm_a)


def _fast_url_ram_get(key: tuple[str, str]) -> str | None:
    now = time.monotonic()
    with _FAST_URL_RAM_LOCK:
        entry = _FAST_URL_RAM.get(key)
        if entry is None:
            return None
        expires_at, val = entry
        if expires_at <= now:
            _FAST_URL_RAM.pop(key, None)
            return None
        _FAST_URL_RAM.move_to_end(key)
        return val


def _fast_url_ram_put(key: tuple[str, str], val: str) -> None:
    ttl = _URL_HIT_TTL_S if val else _URL_MISS_TTL_S
    with _FAST_URL_RAM_LOCK:
        _FAST_URL_RAM[key] = (time.monotonic() + ttl, val)
        _FAST_URL_RAM.move_to_end(key)
        while len(_FAST_URL_RAM) > _RAM_URL_MAX:
            _FAST_URL_RAM.popitem(last=False)


def _fast_url_disk_read(key: tuple[str, str]) -> str | None:
    try:
        h = hashlib.sha256(f"fast|{key[0]}|{key[1]}".encode("utf-8")).hexdigest()[:24]
        p = _url_cache_dir() / f"fast_{h}.txt"
        if p.is_file() and not p.is_symlink() and p.stat().st_size <= 4096:
            text = p.read_text(encoding="utf-8", errors="ignore").strip()
            if text:
                cand = _validate_public_https_cover_url(text)
                if cand and not is_stale_duplicate_chart_cover(cand) and not _is_dead_cover_url(cand):
                    return cand
    except OSError:
        return None
    return None


def _fast_url_disk_write(key: tuple[str, str], url: str) -> None:
    if not url:
        return
    try:
        root = _url_cache_dir()
        h = hashlib.sha256(f"fast|{key[0]}|{key[1]}".encode("utf-8")).hexdigest()[:24]
        target = root / f"fast_{h}.txt"
        _atomic_write_cache_file(target, url.encode("utf-8"))
    except OSError:
        pass


def resolve_track_cover_fast(
    title: str,
    artist: str = "",
    album: str = "",
    *,
    source: str = "",
    rid: str = "",
    proxy: str | None = None,
    timeout: float = 2.4,
) -> str:
    """Fast live HD album cover URL resolver keyed by normalized ``(title, artist)``.

    Uses a bounded in-memory + atomic disk URL cache and queries fast live official artwork
    endpoints within a tight timeout budget:
    1) iTunes Search API (``entity=song&limit=3``, upgrading ``100x100bb`` -> ``600x600bb``)
    2) Deezer Search API (``limit=3`` -> ``album.cover_xl`` / ``cover_big``)
    3) NetEase / Kuwo cover search fallback if available.

    Returns a verified public ``https://...`` HD cover URL, or ``""`` when offline/unavailable.
    Never raises.
    """
    try:
        clean_title = " ".join(str(title or "").split()).strip()
        clean_artist = " ".join(str(artist or "").split()).strip()
        clean_album = " ".join(str(album or "").split()).strip()
        src = _normalize_source_code(source)
        clean_rid = str(rid or "").strip()

        key_title = clean_title or clean_album
        if not key_title and not clean_rid:
            return ""
        cache_key = (
            _fast_url_cache_key(key_title, clean_artist)
            if key_title
            else _fast_url_cache_key(f"rid:{src}:{clean_rid}", "")
        )

        cached = _fast_url_ram_get(cache_key)
        if cached is not None:
            if not cached:
                return ""
            if not _is_dead_cover_url(cached) and not is_stale_duplicate_chart_cover(cached):
                return cached

        disk_hit = _fast_url_disk_read(cache_key)
        if disk_hit:
            _fast_url_ram_put(cache_key, disk_hit)
            return disk_hit

        budget = max(0.25, min(float(timeout or 2.4), 10.0))
        deadline = time.monotonic() + budget
        resolved = ""

        def _accept(raw_u: str) -> str:
            u = _validate_public_https_cover_url(raw_u)
            if not u or is_stale_duplicate_chart_cover(u) or _is_dead_cover_url(u):
                return ""
            return u

        if key_title:
            rem = deadline - time.monotonic()
            if rem > 0.12:
                resolved = _accept(
                    _itunes_cover_fast(
                        clean_title or clean_album,
                        clean_artist,
                        clean_album,
                        timeout=min(rem, max(0.8, budget * 0.55)),
                        proxy=proxy,
                    )
                )

            if not resolved:
                rem = deadline - time.monotonic()
                if rem > 0.12:
                    resolved = _accept(
                        _deezer_cover_fast(
                            clean_title or clean_album,
                            clean_artist,
                            clean_album,
                            timeout=min(rem, max(0.6, budget * 0.45)),
                            proxy=proxy,
                        )
                    )

            if not resolved:
                fallback_order = (
                    (_kuwo_cover_by_search, _netease_cover_by_search)
                    if src == "kw"
                    else (_netease_cover_by_search, _kuwo_cover_by_search)
                )
                for fn in fallback_order:
                    rem = deadline - time.monotonic()
                    if rem <= 0.12:
                        break
                    resolved = _accept(fn(key_title, clean_artist, timeout=min(rem, 1.0), proxy=proxy))
                    if resolved:
                        break

        if not resolved and src == "qq" and clean_rid and _QQ_MID_RE.fullmatch(clean_rid):
            rem = deadline - time.monotonic()
            if rem > 0.12:
                resolved = _accept(_qq_cover_by_songmid(clean_rid, timeout=min(rem, 1.0), proxy=proxy))

        _fast_url_ram_put(cache_key, resolved)
        if resolved:
            _fast_url_disk_write(cache_key, resolved)
        return resolved
    except Exception:
        return ""


def _png_chunk(tag: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(tag)
    crc = zlib.crc32(payload, crc) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)


def _encode_rgba_png(width: int, height: int, rgba: bytes | bytearray) -> bytes:
    """Pure-Python RFC-2083 RGBA PNG encoder used as a headless fallback."""
    stride = width * 4
    scanlines = bytearray((stride + 1) * height)
    dst = 0
    for y in range(height):
        scanlines[dst] = 0  # Filter type 0 (None)
        dst += 1
        src = y * stride
        scanlines[dst : dst + stride] = rgba[src : src + stride]
        dst += stride
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(scanlines), level=6)
    return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")


def _clamp_u8(val: float) -> int:
    if val <= 0.0:
        return 0
    if val >= 255.0:
        return 255
    return int(round(val))


def _blend_pixel_rgba(buf: bytearray, width: int, height: int, x: int, y: int, r: int, g: int, b: int, alpha: float) -> None:
    if x < 0 or y < 0 or x >= width or y >= height or alpha <= 0.0:
        return
    a = min(1.0, alpha)
    inv = 1.0 - a
    off = (y * width + x) * 4
    buf[off] = _clamp_u8(buf[off] * inv + r * a)
    buf[off + 1] = _clamp_u8(buf[off + 1] * inv + g * a)
    buf[off + 2] = _clamp_u8(buf[off + 2] * inv + b * a)
    buf[off + 3] = 255


def _render_textfree_acoustic_png_py(seed_key: str, *, side: int, dark: bool) -> bytes:
    """Pure-Python fallback renderer producing minimalist vinyl grooves, acoustic waves, and tonearm highlight."""
    digest = hashlib.sha256(f"{seed_key}|{'dark' if dark else 'light'}".encode("utf-8")).digest()
    palettes = _ACOUSTIC_DARK_PALETTES if dark else _ACOUSTIC_LIGHT_PALETTES
    c_top, c_mid, c_bot, c_prism, c_metal, c_platter = palettes[digest[0] % len(palettes)]

    buf = bytearray(side * side * 4)
    inv_span = 1.0 / max(1.0, float(side - 1))
    vcx = side * 0.45
    vcy = side * 0.53
    vrad = side * 0.34
    inner_label = vrad * 0.33
    spindle_rad = max(2.0, vrad * 0.075)
    phase = (digest[4] / 255.0) * math.tau
    freq = 1.6 + (digest[5] % 7) * 0.16

    for y in range(side):
        ty = y * inv_span
        for x in range(side):
            tx = x * inv_span
            t = 0.52 * tx + 0.48 * ty
            if t < 0.5:
                k = t * 2.0
                r = c_top[0] + (c_mid[0] - c_top[0]) * k
                g = c_top[1] + (c_mid[1] - c_top[1]) * k
                b = c_top[2] + (c_mid[2] - c_top[2]) * k
            else:
                k = (t - 0.5) * 2.0
                r = c_mid[0] + (c_bot[0] - c_mid[0]) * k
                g = c_mid[1] + (c_bot[1] - c_mid[1]) * k
                b = c_mid[2] + (c_bot[2] - c_mid[2]) * k

            # Subtle acoustic wave prism glow
            wy = side * 0.72 + math.sin(tx * math.tau * freq + phase) * (side * 0.065)
            wd = abs(y - wy)
            if wd < side * 0.028:
                wa = (1.0 - wd / (side * 0.028)) * (0.38 if dark else 0.28)
                r = r * (1.0 - wa) + c_prism[0] * wa
                g = g * (1.0 - wa) + c_prism[1] * wa
                b = b * (1.0 - wa) + c_prism[2] * wa

            # Concentric vinyl disc + grooves + center label
            dx = x - vcx
            dy = y - vcy
            dist = math.hypot(dx, dy)
            if dist <= vrad:
                if dist <= spindle_rad:
                    r, g, b = c_metal
                elif dist <= inner_label:
                    ratio = dist / max(1.0, inner_label)
                    r = c_prism[0] * (0.72 + 0.25 * (1.0 - ratio))
                    g = c_prism[1] * (0.72 + 0.25 * (1.0 - ratio))
                    b = c_prism[2] * (0.72 + 0.25 * (1.0 - ratio))
                else:
                    groove = 0.5 + 0.5 * math.sin((dist - inner_label) * 0.72)
                    sheen = 0.14 if (dx * dy > 0) else 0.03
                    boost = groove * 16.0 + sheen * 42.0
                    r = c_platter[0] + boost
                    g = c_platter[1] + boost
                    b = c_platter[2] + boost
            elif dist <= vrad + 2.0:
                r = r * 0.45 + c_metal[0] * 0.55
                g = g * 0.45 + c_metal[1] * 0.55
                b = b * 0.45 + c_metal[2] * 0.55

            off = (y * side + x) * 4
            buf[off] = _clamp_u8(r)
            buf[off + 1] = _clamp_u8(g)
            buf[off + 2] = _clamp_u8(b)
            buf[off + 3] = 255

    # Gold/silver tonearm shaft from top-right gimbal to vinyl edge
    px0, py0 = side * 0.80, side * 0.20
    px1, py1 = side * 0.67, side * 0.64
    steps = max(side, 64)
    arm_w = max(1, int(round(side * 0.011)))
    for i in range(steps + 1):
        u = i / float(steps)
        ax = int(round(px0 + (px1 - px0) * u))
        ay = int(round(py0 + (py1 - py0) * u))
        for oy in range(-arm_w, arm_w + 1):
            for ox in range(-arm_w, arm_w + 1):
                _blend_pixel_rgba(buf, side, side, ax + ox, ay + oy, c_metal[0], c_metal[1], c_metal[2], 0.92)

    return _encode_rgba_png(side, side, buf)


def generate_textfree_acoustic_artwork(
    seed_key: str,
    *,
    size: int = 320,
    dark: bool = True,
) -> bytes:
    """Generate crisp text-free PNG bytes depicting vinyl grooves, acoustic prism waves, and gold/silver tonearm.

    Contains ZERO text strings so Hero banners and album cards never duplicate title copy inside
    the cover frame. Deterministic per ``(seed_key, size, dark)``, thread-safe (uses ``QImage``
    with a pure-Python PNG fallback), and never raises.
    """
    side = max(32, min(int(size or 320), 1024))
    seed = str(seed_key or "acoustic-artwork").strip() or "acoustic-artwork"
    digest = hashlib.sha256(f"{seed}|{'dark' if dark else 'light'}".encode("utf-8")).digest()
    palettes = _ACOUSTIC_DARK_PALETTES if dark else _ACOUSTIC_LIGHT_PALETTES
    base_top, base_mid, base_bot, base_prism, base_metal, base_platter = palettes[digest[0] % len(palettes)]

    def _jitter(rgb: tuple[int, int, int], jr: int, jg: int, jb: int) -> tuple[int, int, int]:
        return (
            max(0, min(255, rgb[0] + jr)),
            max(0, min(255, rgb[1] + jg)),
            max(0, min(255, rgb[2] + jb)),
        )

    try:
        from PySide6.QtCore import QBuffer, QIODevice, QPointF, QRectF, Qt
        from PySide6.QtGui import (
            QColor,
            QConicalGradient,
            QImage,
            QLinearGradient,
            QPainter,
            QPainterPath,
            QPen,
            QRadialGradient,
        )

        jr = (digest[1] % 11) - 5
        jg = (digest[2] % 11) - 5
        jb = (digest[3] % 11) - 5
        c_top = QColor(*_jitter(base_top, jr, jg, jb))
        c_mid = QColor(*_jitter(base_mid, jr // 2, jg // 2, jb // 2))
        c_bot = QColor(*_jitter(base_bot, -(jr // 2), -(jg // 2), -(jb // 2)))
        c_prism = QColor(*base_prism)
        c_metal = QColor(*base_metal)
        c_platter = QColor(*base_platter)

        img = QImage(side, side, QImage.Format.Format_ARGB32)
        img.fill(c_bot)

        painter = QPainter(img)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        rect = QRectF(0.0, 0.0, float(side), float(side))

        # 1) Studio diagonal backdrop gradient
        bg = QLinearGradient(0.0, 0.0, float(side), float(side))
        bg.setColorAt(0.0, c_top)
        bg.setColorAt(0.55, c_mid)
        bg.setColorAt(1.0, c_bot)
        painter.fillRect(rect, bg)

        # 2) Ambient prism bloom behind the vinyl platter
        bloom_cx = side * (0.28 + (digest[4] % 18) / 100.0)
        bloom_cy = side * (0.24 + (digest[5] % 18) / 100.0)
        bloom = QRadialGradient(QPointF(bloom_cx, bloom_cy), side * 0.72)
        b_hi = QColor(c_prism)
        b_hi.setAlpha(68 if dark else 48)
        b_lo = QColor(c_prism)
        b_lo.setAlpha(0)
        bloom.setColorAt(0.0, b_hi)
        bloom.setColorAt(1.0, b_lo)
        painter.fillRect(rect, bloom)

        # 3) Warm multi-harmonic acoustic prism waves (zero text)
        phase_base = (digest[6] / 255.0) * math.tau
        freq_mul = 1.55 + (digest[7] % 8) * 0.15
        samples = max(48, min(96, side // 3))
        wave_specs = (
            (0.24, 0.048, 56 if dark else 44, 0.0042, c_prism),
            (0.76, 0.056, 86 if dark else 66, 0.0058, c_prism),
            (0.82, 0.038, 68 if dark else 52, 0.0044, c_metal),
            (0.87, 0.026, 38 if dark else 30, 0.0032, QColor(255, 255, 255) if dark else QColor(42, 48, 60)),
        )
        painter.setBrush(Qt.BrushStyle.NoBrush)
        for w_idx, (y_frac, amp_f, alpha_v, width_f, base_col) in enumerate(wave_specs):
            wpath = QPainterPath()
            yc = side * y_frac
            amp = side * amp_f
            phase = phase_base + w_idx * 1.05
            for s in range(samples + 1):
                t = s / float(samples)
                x = t * side
                env = math.sin(t * math.pi) ** 0.72
                y = (
                    yc
                    + math.sin(t * math.tau * freq_mul + phase) * amp * env
                    + math.cos(t * math.tau * (freq_mul * 0.52) - phase * 0.65) * (amp * 0.35) * env
                )
                if s == 0:
                    wpath.moveTo(x, y)
                else:
                    wpath.lineTo(x, y)
            col = QColor(base_col)
            col.setAlpha(alpha_v)
            painter.setPen(
                QPen(col, max(1.0, side * width_f), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
            )
            painter.drawPath(wpath)

        # 4) Minimalist audiophile vinyl disc + micro-grooves + diagonal specular sheen
        vcx = side * (0.44 + ((digest[8] % 5) - 2) * 0.008)
        vcy = side * (0.52 + ((digest[9] % 5) - 2) * 0.008)
        center = QPointF(vcx, vcy)
        vrad = side * 0.345

        # Subtle outer acoustic resonance halo
        for ring_i, mult in enumerate((1.12, 1.24)):
            halo_col = QColor(c_metal if ring_i == 0 else c_prism)
            halo_col.setAlpha((34 if dark else 30) - ring_i * 12)
            painter.setPen(QPen(halo_col, max(0.9, side * 0.003)))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(center, vrad * mult, vrad * mult)

        # Soft shadow beneath vinyl platter
        shadow = QRadialGradient(QPointF(vcx + side * 0.014, vcy + side * 0.022), vrad * 1.12)
        shadow.setColorAt(0.75, QColor(0, 0, 0, 115 if dark else 64))
        shadow.setColorAt(1.0, QColor(0, 0, 0, 0))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(shadow)
        painter.drawEllipse(QPointF(vcx + side * 0.014, vcy + side * 0.022), vrad * 1.12, vrad * 1.12)

        # Vinyl body with subtle diagonal sheen
        platter_grad = QRadialGradient(QPointF(vcx - vrad * 0.25, vcy - vrad * 0.25), vrad * 1.35)
        platter_hi = QColor(
            min(255, c_platter.red() + 26),
            min(255, c_platter.green() + 26),
            min(255, c_platter.blue() + 28),
        )
        platter_lo = QColor(
            max(0, c_platter.red() - 8),
            max(0, c_platter.green() - 8),
            max(0, c_platter.blue() - 8),
        )
        platter_grad.setColorAt(0.0, platter_hi)
        platter_grad.setColorAt(0.65, c_platter)
        platter_grad.setColorAt(1.0, platter_lo)
        painter.setBrush(platter_grad)
        painter.setPen(QPen(QColor(c_metal.red(), c_metal.green(), c_metal.blue(), 110), max(1.0, side * 0.004)))
        painter.drawEllipse(center, vrad, vrad)

        # Conical vinyl light refraction wedge clipped to the vinyl platter
        vinyl_clip = QPainterPath()
        vinyl_clip.addEllipse(center, vrad - 1.0, vrad - 1.0)
        painter.save()
        painter.setClipPath(vinyl_clip)
        sheen_angle = float((digest[10] % 60) + 18)
        conic = QConicalGradient(center, sheen_angle)
        sh_bright = QColor(c_metal)
        sh_bright.setAlpha(46 if dark else 38)
        sh_mid = QColor(c_prism)
        sh_mid.setAlpha(26 if dark else 22)
        sh_none = QColor(255, 255, 255, 0)
        conic.setColorAt(0.00, sh_none)
        conic.setColorAt(0.11, sh_bright)
        conic.setColorAt(0.20, sh_none)
        conic.setColorAt(0.48, sh_none)
        conic.setColorAt(0.58, sh_mid)
        conic.setColorAt(0.68, sh_none)
        conic.setColorAt(1.00, sh_none)
        painter.fillRect(QRectF(vcx - vrad, vcy - vrad, vrad * 2.0, vrad * 2.0), conic)
        painter.restore()

        # Concentric micro-grooves
        painter.setBrush(Qt.BrushStyle.NoBrush)
        for g_idx in range(11):
            frac = 0.42 + g_idx * 0.050
            g_rad = vrad * frac
            if dark:
                g_col = QColor(c_metal if g_idx % 3 == 0 else QColor(255, 255, 255))
                g_col.setAlpha(38 if (g_idx % 3 == 0) else 20)
            else:
                g_col = QColor(c_metal if g_idx % 3 == 0 else QColor(42, 48, 60))
                g_col.setAlpha(68 if (g_idx % 3 == 0) else 34)
            painter.setPen(QPen(g_col, max(0.7, side * 0.0024)))
            painter.drawEllipse(center, g_rad, g_rad)

        # Center acoustic prism label disc (strictly text-free)
        lbl_rad = vrad * 0.34
        lbl_grad = QRadialGradient(QPointF(vcx - lbl_rad * 0.25, vcy - lbl_rad * 0.25), lbl_rad * 1.4)
        lbl_grad.setColorAt(0.0, c_metal)
        lbl_grad.setColorAt(0.45, c_prism)
        lbl_grad.setColorAt(1.0, c_mid)
        painter.setBrush(lbl_grad)
        painter.setPen(QPen(QColor(c_metal.red(), c_metal.green(), c_metal.blue(), 195), max(1.0, side * 0.0045)))
        painter.drawEllipse(center, lbl_rad, lbl_rad)

        # Inner label concentric hairline + metallic spindle hub
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor(255, 255, 255, 78), max(0.8, side * 0.0026)))
        painter.drawEllipse(center, lbl_rad * 0.66, lbl_rad * 0.66)
        spindle_r = max(2.6, vrad * 0.072)
        painter.setBrush(c_bot)
        painter.setPen(QPen(c_metal, max(1.2, side * 0.005)))
        painter.drawEllipse(center, spindle_r, spindle_r)

        # 5) Gold / silver audiophile tonearm anchored at top-right gimbal
        pivot = QPointF(side * 0.805, side * 0.195)
        elbow = QPointF(side * 0.775, side * 0.455)
        tip = QPointF(side * 0.655, side * 0.645)

        # Gimbal housing ring + inner pivot cap
        gimbal_r = side * 0.070
        gimbal_grad = QRadialGradient(QPointF(pivot.x() - gimbal_r * 0.25, pivot.y() - gimbal_r * 0.25), gimbal_r * 1.4)
        gimbal_grad.setColorAt(0.0, c_metal)
        gimbal_grad.setColorAt(0.6, c_platter)
        gimbal_grad.setColorAt(1.0, c_bot)
        painter.setBrush(gimbal_grad)
        painter.setPen(QPen(QColor(c_metal.red(), c_metal.green(), c_metal.blue(), 170), max(1.0, side * 0.004)))
        painter.drawEllipse(pivot, gimbal_r, gimbal_r)
        painter.setBrush(c_metal)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(pivot, gimbal_r * 0.34, gimbal_r * 0.34)

        # Tonearm wand shadow + brushed gold/silver highlight
        arm_path = QPainterPath()
        arm_path.moveTo(pivot)
        arm_path.cubicTo(
            QPointF(side * 0.81, side * 0.34),
            elbow,
            tip,
        )
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(
            QPen(QColor(0, 0, 0, 95 if dark else 45), max(3.2, side * 0.022), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        )
        painter.drawPath(arm_path.translated(side * 0.008, side * 0.010))

        arm_grad = QLinearGradient(pivot, tip)
        arm_grad.setColorAt(0.0, c_metal)
        arm_grad.setColorAt(0.52, QColor(255, 250, 236) if dark else c_metal)
        arm_grad.setColorAt(1.0, c_prism)
        painter.setPen(
            QPen(arm_grad, max(2.2, side * 0.014), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        )
        painter.drawPath(arm_path)

        # Angled cartridge headshell at tonearm tip
        head_p0 = QPointF(tip.x() + side * 0.014, tip.y() - side * 0.018)
        head_p1 = QPointF(tip.x() - side * 0.036, tip.y() + side * 0.046)
        painter.setPen(
            QPen(c_metal, max(3.6, side * 0.024), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        )
        painter.drawLine(head_p0, head_p1)
        painter.setPen(
            QPen(c_prism, max(1.6, side * 0.008), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        )
        painter.drawLine(head_p0, head_p1)

        # 6) Subtle 1px studio metallic inner border
        painter.setBrush(Qt.BrushStyle.NoBrush)
        rim = QColor(255, 255, 255, 28) if dark else QColor(24, 28, 36, 26)
        painter.setPen(QPen(rim, 1.0))
        painter.drawRect(rect.adjusted(0.5, 0.5, -0.5, -0.5))
        painter.end()

        buf = QBuffer()
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        if img.save(buf, "PNG"):
            raw = bytes(buf.data())
            if raw[:4] == b"\x89PNG":
                return raw
    except Exception:
        pass

    return _render_textfree_acoustic_png_py(seed, side=side, dark=dark)


def _center_crop_qimage(img, target_w: int, target_h: int):
    from PySide6.QtCore import Qt

    img.setDevicePixelRatio(1.0)
    scaled = img.scaled(
        target_w,
        target_h,
        Qt.AspectRatioMode.KeepAspectRatioByExpanding,
        Qt.TransformationMode.SmoothTransformation,
    )
    sx = max(0, (scaled.width() - target_w) // 2)
    sy = max(0, (scaled.height() - target_h) // 2)
    return scaled.copy(sx, sy, min(target_w, scaled.width()), min(target_h, scaled.height()))


def compose_quad_cover_mosaic(
    image_bytes_list: Sequence[bytes],
    *,
    size: int = 320,
) -> bytes:
    """Compose 2–4 real album cover images into a sharp 2×2 square mosaic PNG (with 2px hairline gap).

    - 4+ valid images: crisp 2×2 mosaic of the first 4 covers separated by a 2px hairline gap.
    - 2–3 valid images: balanced 2×2 mosaic (``[0, 1, 1, 0]`` for 2 covers; ``[0, 1, 2, 0]`` for 3
      covers) so no adjacent horizontal/vertical tiles duplicate.
    - 1 valid image: clean center-cropped full-bleed ``size×size`` PNG.
    - 0 valid images: text-free studio acoustic artwork PNG fallback.

    Always returns valid ``size×size`` PNG bytes and never raises.
    """
    side = max(32, min(int(size or 320), 1024))
    sep = 2 if side >= 48 else (1 if side >= 24 else 0)
    try:
        from PySide6.QtCore import QBuffer, QIODevice, QPointF, QRect
        from PySide6.QtGui import QColor, QImage, QPainter, QPen

        valid: list[QImage] = []
        for item in (image_bytes_list or ()):
            img = None
            if isinstance(item, QImage):
                if not item.isNull() and item.width() > 0 and item.height() > 0:
                    img = item
            elif isinstance(item, (bytes, bytearray, memoryview)):
                raw = bytes(item)
                if len(raw) >= 12 and is_valid_image_bytes(raw):
                    loaded = QImage()
                    if loaded.loadFromData(raw) and not loaded.isNull() and loaded.width() > 0 and loaded.height() > 0:
                        img = loaded
            if img is not None:
                valid.append(img)
                if len(valid) >= 4:
                    break

        if not valid:
            return generate_textfree_acoustic_artwork("quad-mosaic-fallback", size=side, dark=True)

        canvas = QImage(side, side, QImage.Format.Format_ARGB32)
        canvas.fill(QColor(18, 20, 26, 255))

        painter = QPainter(canvas)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        if len(valid) == 1:
            cropped = _center_crop_qimage(valid[0], side, side)
            painter.drawImage(QRect(0, 0, side, side), cropped)
        else:
            if len(valid) == 2:
                quad = (valid[0], valid[1], valid[1], valid[0])
            elif len(valid) == 3:
                quad = (valid[0], valid[1], valid[2], valid[0])
            else:
                quad = (valid[0], valid[1], valid[2], valid[3])

            w0 = (side - sep) // 2
            w1 = side - sep - w0
            h0 = (side - sep) // 2
            h1 = side - sep - h0
            rects = (
                QRect(0, 0, w0, h0),
                QRect(w0 + sep, 0, w1, h0),
                QRect(0, h0 + sep, w0, h1),
                QRect(w0 + sep, h0 + sep, w1, h1),
            )
            for tile_img, dst_rect in zip(quad, rects):
                cropped = _center_crop_qimage(tile_img, dst_rect.width(), dst_rect.height())
                painter.drawImage(dst_rect, cropped)

            if sep > 0:
                seam_pen = QPen(QColor(255, 255, 255, 24), 1.0)
                painter.setPen(seam_pen)
                cx = float(w0) + sep * 0.5
                cy = float(h0) + sep * 0.5
                painter.drawLine(QPointF(cx, 0.0), QPointF(cx, float(side)))
                painter.drawLine(QPointF(0.0, cy), QPointF(float(side), cy))

        painter.end()

        buf = QBuffer()
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        if canvas.save(buf, "PNG"):
            raw_png = bytes(buf.data())
            if raw_png[:4] == b"\x89PNG":
                return raw_png
    except Exception:
        pass

    return generate_textfree_acoustic_artwork("quad-mosaic-fallback", size=side, dark=True)


def fetch_track_lrc(
    *,
    source: str = "",
    rid: str = "",
    timeout: float = 3.0,
    proxy: str | None = None,
) -> str:
    """Best-effort SSRF-safe public synced ``.lrc`` fetcher for NetEase / QQ tracks.

    Validates all outbound requests through :func:`_fetch_json_pinned` (public-IP DNS
    pinning). Returns normalized LRC text or ``""`` when unavailable/offline. Never raises.
    """
    try:
        src = _normalize_source_code(source)
        clean_rid = str(rid or "").strip()
        if not src or not clean_rid:
            return ""

        key = (src, clean_rid)
        now = time.monotonic()
        with _LRC_RAM_LOCK:
            hit = _LRC_RAM.get(key)
            if hit is not None:
                if hit[0] > now:
                    _LRC_RAM.move_to_end(key)
                    return hit[1]
                _LRC_RAM.pop(key, None)

        budget = max(0.3, min(float(timeout or 3.0), 8.0))
        lrc_raw = ""

        if src == "wy" and clean_rid.isdigit():
            url = "https://music.163.com/api/song/lyric?" + urlencode(
                {"id": clean_rid, "lv": "1", "kv": "1", "tv": "-1"}
            )
            data = _fetch_json_pinned(
                url,
                method="GET",
                referer="https://music.163.com/",
                timeout=budget,
                proxy=proxy,
            )
            if isinstance(data, dict):
                lrc_obj = data.get("lrc")
                if isinstance(lrc_obj, dict):
                    lrc_raw = str(lrc_obj.get("lyric") or "")

        elif src == "qq" and _QQ_MID_RE.fullmatch(clean_rid):
            url = "https://c.y.qq.com/lyric/fcgi-bin/fcg_query_lyric_new.fcg?" + urlencode(
                {"songmid": clean_rid, "format": "json", "nobase64": "1"}
            )
            data = _fetch_json_pinned(
                url,
                method="GET",
                referer="https://y.qq.com/",
                timeout=budget,
                proxy=proxy,
            )
            if isinstance(data, dict):
                cand = str(data.get("lyric") or "").strip()
                if cand and not _LRC_TIMESTAMP_RE.search(cand):
                    try:
                        decoded = base64.b64decode(cand, validate=False).decode("utf-8", errors="ignore")
                        if _LRC_TIMESTAMP_RE.search(decoded):
                            cand = decoded
                    except Exception:
                        pass
                lrc_raw = cand

        normalized = normalize_lrc_lyrics(lrc_raw)
        ttl = _URL_HIT_TTL_S if normalized else _URL_MISS_TTL_S
        with _LRC_RAM_LOCK:
            _LRC_RAM[key] = (time.monotonic() + ttl, normalized)
            _LRC_RAM.move_to_end(key)
            while len(_LRC_RAM) > _LRC_RAM_MAX:
                _LRC_RAM.popitem(last=False)
        return normalized
    except Exception:
        return ""


__all__ = [
    "MAX_COVER_BYTES",
    "clear_cover_cache",
    "compose_quad_cover_mosaic",
    "extract_dominant_ambient_rgb",
    "fetch_cover_bytes",
    "fetch_track_cover_bytes",
    "fetch_track_lrc",
    "generate_textfree_acoustic_artwork",
    "inspect_image_info",
    "is_stale_duplicate_chart_cover",
    "is_valid_image_bytes",
    "normalize_lrc_lyrics",
    "resolve_track_cover_fast",
    "resolve_track_cover_url",
    "upgrade_artwork_url_hd",
    "upgrade_cover_url",
]
