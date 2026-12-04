"""Hardened HTTP transport for the isolated JavDB workspace.

Enforces strict official-host boundaries for HTML/session requests, public HTTPS
port-443 SSRF/DNS-rebinding guards on every redirect hop, per-request proxy
routing without touching ``os.environ`` or ``trust_env``, bounded streaming body
reads, and zero-cookie CDN poster fetches.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import ipaddress
import socket
import threading
from typing import Any
from urllib.parse import urljoin, urlsplit

import requests
from requests.adapters import HTTPAdapter
from requests.cookies import RequestsCookieJar

from . import live_catalog
from .javdb_models import HOME_URL, JavdbPageState
from .javdb_session import ALLOWED_SITE_HOSTS, JavdbSessionStore, redact_sensitive_text
from .settings import normalize_proxy_url

PROXY_MODES: tuple[str, ...] = ("global", "direct", "custom")
DEFAULT_USER_AGENT: str = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)

_REDIRECT_STATUS_CODES: frozenset[int] = frozenset({301, 302, 303, 307, 308})
_LOCAL_HOST_SUFFIXES: tuple[str, ...] = (".localhost", ".local", ".internal", ".lan")
_NAT64_WELL_KNOWN_PREFIX = ipaddress.ip_network("64:ff9b::/96")
_MAX_URL_LENGTH = 8192
_STREAM_CHUNK_SIZE = 32768
_POOL_CONNECTIONS = 8
_POOL_MAXSIZE = 16

__all__ = [
    "DEFAULT_USER_AGENT",
    "JavdbHttpResponse",
    "JavdbTransport",
    "JavdbTransportError",
    "PROXY_MODES",
    "decode_javdb_image_body",
    "is_allowed_site_url",
    "is_safe_public_https_url",
]


class JavdbTransportError(RuntimeError):
    """Transport error carrying a normalized ``JavdbPageState`` and redacted message."""

    def __init__(
        self,
        message: str,
        *,
        state: JavdbPageState = JavdbPageState.NETWORK_ERROR,
        cancelled: bool = False,
    ) -> None:
        super().__init__(redact_sensitive_text(str(message or "")))
        self.state = state
        self.cancelled = bool(cancelled)


class _NullCookieJar(RequestsCookieJar):
    """Cookie jar that permanently discards all cookies so ``requests.Session`` never leaks them."""

    def set_cookie(self, cookie: Any, *args: Any, **kwargs: Any) -> None:
        del cookie, args, kwargs
        return None

    def set(self, name: str, value: str | None, **kwargs: Any) -> None:
        del name, value, kwargs
        return None

    def update(self, other: Any) -> None:
        del other
        return None

    def extract_cookies(self, response: Any, request: Any) -> None:
        del response, request
        return None


def _has_unsafe_url_chars(url: str) -> bool:
    return "\\" in url or any(ord(ch) <= 32 or ord(ch) == 127 or ch.isspace() for ch in url)


def _is_public_ip(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if address.version == 6 and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    if address.version == 6:
        if (
            address.is_site_local
            or address.sixtofour is not None
            or address.teredo is not None
            or address in _NAT64_WELL_KNOWN_PREFIX
        ):
            return False
    return not (
        not address.is_global
        or address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_multicast
        or address.is_unspecified
    )


def _parse_ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    try:
        packed = socket.inet_aton(host)
    except (OSError, UnicodeError):
        return None
    return ipaddress.IPv4Address(packed)


def is_allowed_site_url(url: str) -> bool:
    """Return True iff *url* targets an official JavDB host over HTTPS port 443 with no userinfo."""
    if not isinstance(url, str) or not url or len(url) > _MAX_URL_LENGTH:
        return False
    if _has_unsafe_url_chars(url):
        return False
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return False
    if parsed.scheme.lower() != "https":
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    if port is not None and port != 443:
        return False
    host = (parsed.hostname or "").lower()
    return host in ALLOWED_SITE_HOSTS


def is_safe_public_https_url(url: str, *, resolve_dns: bool = True) -> bool:
    """Return True iff *url* is a public HTTPS port-443 URL free of private/local SSRF targets."""
    if not isinstance(url, str) or not url or len(url) > _MAX_URL_LENGTH:
        return False
    if _has_unsafe_url_chars(url):
        return False
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return False
    if parsed.scheme.lower() != "https":
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    if port is not None and port != 443:
        return False
    raw_host = parsed.hostname
    if not raw_host or "%" in raw_host:
        return False
    canonical_host = raw_host.rstrip(".").lower()
    if (
        not canonical_host
        or len(canonical_host) > 253
        or canonical_host == "localhost"
        or canonical_host.endswith(_LOCAL_HOST_SUFFIXES)
    ):
        return False

    literal = _parse_ip_literal(canonical_host)
    if literal is not None:
        if not _is_public_ip(literal):
            return False
    else:
        try:
            canonical_host.encode("idna").decode("ascii")
        except UnicodeError:
            return False

    if resolve_dns:
        try:
            live_catalog.resolve_public_addresses(canonical_host, 443)
        except (live_catalog.PublicHTTPURLError, OSError, ValueError):
            return False
    return True


@dataclass(frozen=True)
class JavdbHttpResponse:
    """Bounded HTTP response returned by :meth:`JavdbTransport.get_html`."""

    status_code: int
    final_url: str
    headers: dict[str, str]
    body: bytes
    text: str


def _get_header_ci(headers: Mapping[str, Any] | None, name: str) -> str:
    if not headers:
        return ""
    target = name.lower()
    for key, val in headers.items():
        if str(key).lower() == target:
            return str(val)
    return ""


def _strip_set_cookie_headers(headers: Mapping[str, Any] | None) -> dict[str, str]:
    if not headers:
        return {}
    return {
        str(key): str(val)
        for key, val in headers.items()
        if str(key).lower() != "set-cookie"
    }


def _extract_set_cookies(resp: Any) -> list[str]:
    raw = getattr(resp, "raw", None)
    raw_headers = getattr(raw, "headers", None) if raw is not None else None
    if raw_headers is not None:
        getlist = getattr(raw_headers, "getlist", None)
        if callable(getlist):
            items = getlist("Set-Cookie")
            if items:
                return [str(item) for item in items if item]
        get_all = getattr(raw_headers, "get_all", None)
        if callable(get_all):
            items = get_all("Set-Cookie")
            if items:
                return [str(item) for item in items if item]
    orig = getattr(raw, "_original_response", None) if raw is not None else None
    msg = getattr(orig, "msg", None) if orig is not None else None
    if msg is not None:
        get_all = getattr(msg, "get_all", None)
        if callable(get_all):
            items = get_all("Set-Cookie")
            if items:
                return [str(item) for item in items if item]
    header_val = _get_header_ci(getattr(resp, "headers", None), "Set-Cookie")
    if header_val:
        return [header_val]
    return []


def _close_response(resp: Any) -> None:
    close_fn = getattr(resp, "close", None)
    if callable(close_fn):
        try:
            close_fn()
        except Exception:
            pass


def _raise_if_aborted(
    cancel_check: Callable[[], bool] | None,
    *,
    closed_check: Callable[[], bool] | None = None,
    label: str = "Request",
) -> None:
    if callable(closed_check) and closed_check():
        raise JavdbTransportError(
            f"{label} aborted: transport closed",
            state=JavdbPageState.NETWORK_ERROR,
            cancelled=True,
        )
    if callable(cancel_check) and cancel_check():
        raise JavdbTransportError(
            f"{label} cancelled",
            state=JavdbPageState.NETWORK_ERROR,
            cancelled=True,
        )


def _read_bounded_body(
    resp: Any,
    max_bytes: int,
    *,
    cancel_check: Callable[[], bool] | None = None,
    closed_check: Callable[[], bool] | None = None,
    label: str = "Request",
) -> bytes:
    _raise_if_aborted(cancel_check, closed_check=closed_check, label=label)
    limit = max(0, int(max_bytes))
    cl_raw = _get_header_ci(getattr(resp, "headers", None), "Content-Length").strip()
    if cl_raw.isdigit() and int(cl_raw) > limit:
        raise JavdbTransportError(
            f"Response body exceeds limit ({limit} bytes)",
            state=JavdbPageState.NETWORK_ERROR,
        )
    buf = bytearray()
    try:
        for chunk in resp.iter_content(chunk_size=_STREAM_CHUNK_SIZE):
            _raise_if_aborted(cancel_check, closed_check=closed_check, label=label)
            if not chunk:
                continue
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8", errors="replace")
            buf.extend(chunk)
            if len(buf) > limit:
                raise JavdbTransportError(
                    f"Response body exceeds limit ({limit} bytes)",
                    state=JavdbPageState.NETWORK_ERROR,
                )
    except (requests.RequestException, OSError) as exc:
        _raise_if_aborted(cancel_check, closed_check=closed_check, label=label)
        raise JavdbTransportError(
            f"Failed reading response body: {redact_sensitive_text(str(exc))}",
            state=JavdbPageState.NETWORK_ERROR,
        ) from None
    return bytes(buf)


_IMAGE_MAGIC_PREFIXES: tuple[bytes, ...] = (
    b"\xff\xd8\xff",  # JPEG (SOI + JFIF/Exif marker)
    b"\x89PNG\r\n\x1a\n",  # PNG
    b"GIF87a",  # GIF
    b"GIF89a",
)


def _looks_like_image(body: bytes) -> bool:
    """Return True when the body starts with a known image container magic.

    RIFF/WEBP and ftyp/AVIF are validated lazily too; the goal is only to
    decide whether an image body needs the JavDB CDN de-obfuscation pass.
    """
    if len(body) < 12:
        return False
    for prefix in _IMAGE_MAGIC_PREFIXES:
        if body.startswith(prefix):
            return True
    if body[:4] == b"RIFF" and body[8:12] == b"WEBP":
        return True
    if body[4:8] == b"ftyp":
        return True
    return False


def decode_javdb_image_body(body: bytes) -> bytes:
    """De-obfuscate image bytes served by the JavDB image CDN.

    The official app CDN (tp.spfcas.com) answers poster/cover requests with a
    container where byte 0 carries a per-response single-byte XOR key and the
    remaining bytes are the real image XORed with that key. Plain image bodies
    from any other host start with a normal magic and pass through unchanged.
    """
    if not body or _looks_like_image(body):
        return body
    key = body[0]
    if key == 0:
        return body
    payload = body[1:]
    # C-level XOR of the whole payload with the repeating key byte.
    mask = int.from_bytes(bytes([key]) * len(payload), "big")
    plain = (int.from_bytes(payload, "big") ^ mask).to_bytes(len(payload), "big")
    if _looks_like_image(plain):
        return plain
    return body


def _decode_html_body(body: bytes, resp: Any) -> str:
    if not body:
        return ""
    encoding = ""
    content_type = _get_header_ci(getattr(resp, "headers", None), "Content-Type")
    if content_type:
        for part in content_type.split(";")[1:]:
            key, sep, val = part.partition("=")
            if sep and key.strip().lower() == "charset":
                encoding = val.strip().strip("\"'")
                break
    if not encoding:
        resp_enc = getattr(resp, "encoding", None)
        if (
            isinstance(resp_enc, str)
            and resp_enc.strip()
            and resp_enc.strip().lower() not in {"iso-8859-1", "latin-1", "latin1"}
        ):
            encoding = resp_enc.strip()
    if not encoding:
        encoding = "utf-8"
    try:
        return body.decode(encoding, errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


class JavdbTransport:
    """Isolated HTTP client for JavDB HTML pages and zero-cookie CDN poster downloads."""

    def __init__(
        self,
        session_store: JavdbSessionStore,
        *,
        proxy_mode: str = "global",
        custom_proxy: str = "",
        global_proxy_getter: Callable[[], str | None] | None = None,
        timeout: float = 12.0,
        max_bytes: int = 3 * 1024 * 1024,
        max_redirects: int = 5,
    ) -> None:
        self._session_store = session_store
        self._global_proxy_getter = global_proxy_getter
        raw_timeout = float(timeout)
        self._timeout = raw_timeout if raw_timeout > 0 else 12.0
        self._max_bytes = max(1, int(max_bytes))
        self._max_redirects = max(0, int(max_redirects))
        self._lock = threading.RLock()
        self._closed = False
        self._proxy_mode = "global"
        self._custom_proxy = ""
        self.set_proxy_config(proxy_mode, custom_proxy)

        self._session = requests.Session()
        self._session.trust_env = False
        self._session.verify = True
        self._session.cookies = _NullCookieJar()
        self._https_adapter = HTTPAdapter(
            pool_connections=_POOL_CONNECTIONS,
            pool_maxsize=_POOL_MAXSIZE,
        )
        prev_https_adapter = self._session.adapters.get("https://")
        self._session.mount("https://", self._https_adapter)
        if prev_https_adapter is not None and prev_https_adapter is not self._https_adapter:
            try:
                prev_https_adapter.close()
            except Exception:
                pass

    def __repr__(self) -> str:
        with self._lock:
            mode = self._proxy_mode
            closed = self._closed
        return f"JavdbTransport(proxy_mode={mode!r}, closed={closed!r})"

    @property
    def is_closed(self) -> bool:
        with self._lock:
            return self._closed

    def _is_closed(self) -> bool:
        with self._lock:
            return self._closed

    @property
    def proxy_mode(self) -> str:
        with self._lock:
            return self._proxy_mode

    @property
    def custom_proxy(self) -> str:
        with self._lock:
            return self._custom_proxy

    def effective_proxy(self) -> str | None:
        """Return the validated proxy URL active for the current mode, or ``None`` for direct."""
        with self._lock:
            mode = self._proxy_mode
            custom = self._custom_proxy
            getter = self._global_proxy_getter
        if mode == "direct":
            return None
        if mode == "custom":
            return normalize_proxy_url(custom)
        if callable(getter):
            try:
                raw_global = getter()
            except Exception:
                return None
            return normalize_proxy_url(raw_global)
        return None

    def set_proxy_config(self, proxy_mode: str, custom_proxy: str = "") -> str | None:
        """Update proxy mode/custom URL at runtime and return :meth:`effective_proxy`."""
        mode = str(proxy_mode or "").strip().lower()
        if mode not in PROXY_MODES:
            mode = "global"
        cleaned_custom = str(custom_proxy or "").strip()
        with self._lock:
            self._proxy_mode = mode
            self._custom_proxy = cleaned_custom
        return self.effective_proxy()

    def get_html(
        self,
        url: str,
        *,
        referer: str = HOME_URL,
        cancel_check: Callable[[], bool] | None = None,
    ) -> JavdbHttpResponse:
        """Fetch an official JavDB HTML page with strict hop-by-hop validation and cookie sync."""
        _raise_if_aborted(cancel_check, closed_check=self._is_closed, label="HTML request")
        if not isinstance(url, str):
            raise JavdbTransportError(
                "Invalid site URL",
                state=JavdbPageState.PERMISSION_DENIED,
            )

        proxy = self.effective_proxy()
        proxies = {"http": proxy, "https": proxy} if proxy else None
        resolve_dns = proxy is None

        cur_url = url
        cur_referer = referer if isinstance(referer, str) else ""
        if not is_allowed_site_url(cur_url) or not is_safe_public_https_url(
            cur_url, resolve_dns=resolve_dns
        ):
            raise JavdbTransportError(
                f"Blocked disallowed or non-public site URL: {redact_sensitive_text(cur_url)}",
                state=JavdbPageState.PERMISSION_DENIED,
            )

        for hop in range(self._max_redirects + 1):
            if hop > 0:
                _raise_if_aborted(None, closed_check=self._is_closed, label="HTML request")
            headers: dict[str, str] = {
                "User-Agent": DEFAULT_USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
            }
            if cur_referer and is_allowed_site_url(cur_referer):
                headers["Referer"] = cur_referer
            cookie_hdr = self._session_store.cookie_header_for(cur_url)
            if cookie_hdr:
                headers["Cookie"] = cookie_hdr

            self._session.cookies.clear()
            try:
                resp = self._session.request(
                    "GET",
                    cur_url,
                    headers=headers,
                    proxies=proxies,
                    timeout=self._timeout,
                    allow_redirects=False,
                    stream=True,
                )
            except (requests.RequestException, OSError) as exc:
                _raise_if_aborted(cancel_check, closed_check=self._is_closed, label="HTML request")
                raise JavdbTransportError(
                    f"HTTP request failed: {redact_sensitive_text(str(exc))}",
                    state=JavdbPageState.NETWORK_ERROR,
                ) from None
            finally:
                self._session.cookies.clear()

            try:
                cur_host = (urlsplit(cur_url).hostname or "").lower()
                for raw_sc in _extract_set_cookies(resp):
                    self._session_store.ingest_set_cookie(
                        raw_sc,
                        default_domain=cur_host or "javdb.com",
                    )

                status_code = int(resp.status_code)
                location = _get_header_ci(getattr(resp, "headers", None), "Location").strip()
                if status_code in _REDIRECT_STATUS_CODES and location:
                    _raise_if_aborted(
                        cancel_check, closed_check=self._is_closed, label="HTML request"
                    )
                    next_url = urljoin(cur_url, location)
                    if not is_allowed_site_url(next_url) or not is_safe_public_https_url(
                        next_url, resolve_dns=resolve_dns
                    ):
                        raise JavdbTransportError(
                            f"Blocked unsafe redirect target: {redact_sensitive_text(next_url)}",
                            state=JavdbPageState.PERMISSION_DENIED,
                        )
                    if hop >= self._max_redirects:
                        raise JavdbTransportError(
                            f"Too many redirects (max {self._max_redirects})",
                            state=JavdbPageState.NETWORK_ERROR,
                        )
                    cur_referer = cur_url
                    cur_url = next_url
                    continue

                body = _read_bounded_body(
                    resp,
                    self._max_bytes,
                    cancel_check=cancel_check,
                    closed_check=self._is_closed,
                    label="HTML request",
                )
                text = _decode_html_body(body, resp)
                clean_headers = _strip_set_cookie_headers(getattr(resp, "headers", None))
                return JavdbHttpResponse(
                    status_code=status_code,
                    final_url=cur_url,
                    headers=clean_headers,
                    body=body,
                    text=text,
                )
            finally:
                _close_response(resp)

        raise JavdbTransportError(
            f"Too many redirects (max {self._max_redirects})",
            state=JavdbPageState.NETWORK_ERROR,
        )

    def fetch_poster_bytes(
        self,
        url: str,
        *,
        max_bytes: int = 4 * 1024 * 1024,
        cancel_check: Callable[[], bool] | None = None,
    ) -> bytes:
        """Download poster bytes over public HTTPS port 443 without sending any cookies."""
        _raise_if_aborted(cancel_check, closed_check=self._is_closed, label="Poster request")
        if not isinstance(url, str):
            raise JavdbTransportError(
                "Invalid poster URL",
                state=JavdbPageState.PERMISSION_DENIED,
            )

        proxy = self.effective_proxy()
        proxies = {"http": proxy, "https": proxy} if proxy else None
        resolve_dns = proxy is None

        cur_url = url
        if not is_safe_public_https_url(cur_url, resolve_dns=resolve_dns):
            raise JavdbTransportError(
                f"Blocked unsafe poster URL: {redact_sensitive_text(cur_url)}",
                state=JavdbPageState.PERMISSION_DENIED,
            )

        for hop in range(self._max_redirects + 1):
            if hop > 0:
                _raise_if_aborted(None, closed_check=self._is_closed, label="Poster request")
            headers: dict[str, str] = {
                "User-Agent": DEFAULT_USER_AGENT,
                "Accept": "image/*,*/*;q=0.8",
                "Referer": HOME_URL,
            }

            self._session.cookies.clear()
            try:
                resp = self._session.request(
                    "GET",
                    cur_url,
                    headers=headers,
                    proxies=proxies,
                    timeout=self._timeout,
                    allow_redirects=False,
                    stream=True,
                )
            except (requests.RequestException, OSError) as exc:
                _raise_if_aborted(
                    cancel_check, closed_check=self._is_closed, label="Poster request"
                )
                raise JavdbTransportError(
                    f"Poster request failed: {redact_sensitive_text(str(exc))}",
                    state=JavdbPageState.NETWORK_ERROR,
                ) from None
            finally:
                self._session.cookies.clear()

            try:
                status_code = int(resp.status_code)
                location = _get_header_ci(getattr(resp, "headers", None), "Location").strip()
                if status_code in _REDIRECT_STATUS_CODES and location:
                    _raise_if_aborted(
                        cancel_check, closed_check=self._is_closed, label="Poster request"
                    )
                    next_url = urljoin(cur_url, location)
                    if not is_safe_public_https_url(next_url, resolve_dns=resolve_dns):
                        raise JavdbTransportError(
                            "Blocked unsafe poster redirect target: "
                            f"{redact_sensitive_text(next_url)}",
                            state=JavdbPageState.PERMISSION_DENIED,
                        )
                    if hop >= self._max_redirects:
                        raise JavdbTransportError(
                            f"Too many poster redirects (max {self._max_redirects})",
                            state=JavdbPageState.NETWORK_ERROR,
                        )
                    cur_url = next_url
                    continue

                if status_code != 200:
                    _raise_if_aborted(
                        cancel_check, closed_check=self._is_closed, label="Poster request"
                    )
                    raise JavdbTransportError(
                        f"Poster request returned HTTP {status_code}",
                        state=JavdbPageState.NETWORK_ERROR,
                    )

                body = _read_bounded_body(
                    resp,
                    max_bytes,
                    cancel_check=cancel_check,
                    closed_check=self._is_closed,
                    label="Poster request",
                )
                return decode_javdb_image_body(body)
            finally:
                _close_response(resp)

        raise JavdbTransportError(
            f"Too many poster redirects (max {self._max_redirects})",
            state=JavdbPageState.NETWORK_ERROR,
        )

    def close(self) -> None:
        """Idempotently close the underlying ``requests.Session`` and its adapter pools."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            session = self._session
            https_adapter = self._https_adapter
            adapters = list(getattr(session, "adapters", {}).values())
        try:
            session.close()
        except Exception:
            pass
        closed_ids: set[int] = set()
        for adapter in (*adapters, https_adapter):
            if adapter is None or id(adapter) in closed_ids:
                continue
            closed_ids.add(id(adapter))
            close_fn = getattr(adapter, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass

    def __enter__(self) -> JavdbTransport:
        return self

    def __exit__(self, *_exc: object) -> bool:
        self.close()
        return False
