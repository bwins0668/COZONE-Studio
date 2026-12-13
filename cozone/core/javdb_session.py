"""Isolated, thread-safe JavDB session store with strict host scoping,
sensitive-text redaction, and opt-in Windows DPAPI persistence.

Pure Python stdlib only: zero Qt imports, zero third-party dependencies,
zero disk writes unless DPAPI persistence is explicitly enabled or invoked.
"""
from __future__ import annotations

from collections.abc import Mapping
import ctypes
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import threading
import time
from typing import Any
from urllib.parse import urlsplit

from .javdb_models import (
    SITE_BASE_URL,
    SITE_HOST,
    _canonical_official_host,
    allowed_site_hosts,
    is_official_site_host,
)

ALLOWED_SITE_HOSTS: frozenset[str] = frozenset({"javdb.com", "www.javdb.com"})
_PERSISTENT_LOGIN_COOKIE_NAMES: frozenset[str] = frozenset(
    {
        "remember_me_token",
        "remember_user_token",
        "remember_token",
        "remember_me",
    }
)
_SESSION_COOKIE_NAMES: frozenset[str] = frozenset(
    {
        "_jdb_session",
        "remember_me_token",
        "remember_user_token",
        "remember_token",
        "remember_me",
    }
)
_SESSION_NAME_TOKENS: tuple[str, ...] = ("session", "token", "auth")

_DPAPI_MAGIC: bytes = b"OGJDBDP1"
_DPAPI_ENTROPY: bytes = b"COZONE-JavDB-Session-v1"
_CRYPTPROTECT_UI_FORBIDDEN: int = 0x1
_MAX_DPAPI_FILE_BYTES: int = 1024 * 1024
_MAX_URL_LENGTH: int = 8192
_MAX_ACCOUNT_HINT_LEN: int = 80

_RE_CONTROL_CHARS: re.Pattern[str] = re.compile(r"[\x00-\x1f\x7f]+")
_RE_BAD_COOKIE_NAME: re.Pattern[str] = re.compile(r"[\x00-\x1f\x7f;= \t]")
_RE_BAD_URL_CHARS: re.Pattern[str] = re.compile(r"[\x00-\x1f\x7f\\\s]")

_RE_SENSITIVE_HEADER: re.Pattern[str] = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])"
    r"((?:Set-Cookie|Cookie|Proxy-Authorization|Authorization|"
    r"X-CSRF-Token|X-Auth-Token|X-Api-Key)[ \t]*:[ \t]*)"
    r"([^\r\n]+)"
)
_RE_BEARER_TOKEN: re.Pattern[str] = re.compile(
    r"(?i)\b(Bearer[ \t]+)(?!\[REDACTED\])([^\s\"';,<>)\]]+)"
)
_RE_INLINE_COOKIE: re.Pattern[str] = re.compile(
    r"(?i)\b(_jdb_session|remember_me_token|remember_user_token|remember_token|"
    r"remember_me|cf_clearance|session_id|csrf_token|authenticity_token|"
    r"access_token|refresh_token)=([^;\s&\"'<>]+)"
)
_RE_SIGNED_QUERY: re.Pattern[str] = re.compile(
    r"(?i)([?&](?:token|sig|signature|sign|key|apikey|api_key|expires|exp|auth|"
    r"auth_token|access_token|secret|ticket|pass|password|session_id|csrf_token)=)"
    r"([^&\s\"'#<>]+)"
)
_RE_URL_CREDENTIALS: re.Pattern[str] = re.compile(
    r"(?i)(https?|socks5h?|socks4a?)://([^:@/\s]*):([^@/\s]*)@"
)
_RE_URL_USERINFO: re.Pattern[str] = re.compile(
    r"(?i)(https?|socks5h?|socks4a?)://(?!\[REDACTED\]@)([^:@/\s]+)@"
)
_REDACTION_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (_RE_SENSITIVE_HEADER, r"\1[REDACTED]"),
    (_RE_BEARER_TOKEN, r"\1[REDACTED]"),
    (_RE_INLINE_COOKIE, r"\1=[REDACTED]"),
    (_RE_SIGNED_QUERY, r"\1[REDACTED]"),
    (_RE_URL_CREDENTIALS, r"\1://[REDACTED]:[REDACTED]@"),
    (_RE_URL_USERINFO, r"\1://[REDACTED]@"),
)

_DPAPI_DLL_LOCK = threading.Lock()
_DPAPI_DLLS: tuple[Any, Any] | None = None


def _has_control_chars(value: str) -> bool:
    return _RE_CONTROL_CHARS.search(value) is not None


def _normalize_cache_path(path: Path) -> str:
    try:
        return os.path.normcase(os.path.abspath(os.fspath(path)))
    except OSError:
        return os.path.normcase(str(path))


def _normalize_domain(domain: object) -> str | None:
    if not isinstance(domain, str) or _has_control_chars(domain):
        return None
    norm = domain.strip().lower()
    if norm.startswith("."):
        norm = norm[1:]
    if not norm or "/" in norm or ":" in norm or "@" in norm or " " in norm:
        return None
    if not is_official_site_host(norm):
        return None
    return norm


def _canonical_domain(domain: str) -> str:
    low = domain.lower()
    return low[4:] if low.startswith("www.") else low


def _domain_matches(cookie_domain: str, request_host: str) -> bool:
    if cookie_domain == request_host:
        return True
    return is_official_site_host(cookie_domain) and is_official_site_host(request_host)


def _normalize_official_base_url(url: object) -> str | None:
    if not isinstance(url, str) or _has_control_chars(url):
        return None
    raw = url.strip()
    if not raw or len(raw) > _MAX_URL_LENGTH or _RE_BAD_URL_CHARS.search(raw) is not None:
        return None
    if "://" in raw:
        try:
            parts = urlsplit(raw)
            port = parts.port
        except ValueError:
            return None
        if parts.scheme.lower() != "https":
            return None
        if parts.username is not None or parts.password is not None or "@" in parts.netloc:
            return None
        if port is not None and port != 443:
            return None
        canonical = _canonical_official_host(parts.hostname or "")
    else:
        if "/" in raw or ":" in raw or "@" in raw:
            return None
        canonical = _canonical_official_host(raw)
    if canonical is None:
        return None
    return f"https://{canonical}"


def _path_matches(cookie_path: str, request_path: str) -> bool:
    if request_path == cookie_path:
        return True
    if not request_path.startswith(cookie_path):
        return False
    return cookie_path.endswith("/") or request_path[len(cookie_path)] == "/"


def _sanitize_account_hint(hint: object) -> str:
    raw = "" if hint is None else str(hint)
    cleaned = _RE_CONTROL_CHARS.sub("", raw)
    return cleaned.strip()[:_MAX_ACCOUNT_HINT_LEN]


def redact_sensitive_text(text: str) -> str:
    """Mask HTTP auth/cookie headers, Bearer tokens, inline session tokens,
    signed query params, and URL/proxy credentials while preserving diagnostics.
    """
    raw = "" if text is None else str(text)
    if not raw:
        return ""
    redacted = raw
    for pattern, replacement in _REDACTION_RULES:
        redacted = pattern.sub(replacement, redacted)
    return redacted


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.c_uint32),
        ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
    ]


def _make_blob(data: bytes) -> tuple[_DataBlob, ctypes.Array[ctypes.c_char]]:
    buf = ctypes.create_string_buffer(data)
    ptr = ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))
    return _DataBlob(len(data), ptr), buf


def _get_dpapi_dlls() -> tuple[Any, Any]:
    global _DPAPI_DLLS
    if sys.platform != "win32":
        raise RuntimeError("Windows DPAPI persistence is only supported on Windows")
    dlls = _DPAPI_DLLS
    if dlls is not None:
        return dlls
    with _DPAPI_DLL_LOCK:
        if _DPAPI_DLLS is None:
            crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.LocalFree.argtypes = [ctypes.c_void_p]
            kernel32.LocalFree.restype = ctypes.c_void_p
            dpapi_argtypes = [
                ctypes.POINTER(_DataBlob),
                ctypes.c_void_p,
                ctypes.POINTER(_DataBlob),
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_uint32,
                ctypes.POINTER(_DataBlob),
            ]
            crypt32.CryptProtectData.argtypes = dpapi_argtypes
            crypt32.CryptProtectData.restype = ctypes.c_int
            crypt32.CryptUnprotectData.argtypes = dpapi_argtypes
            crypt32.CryptUnprotectData.restype = ctypes.c_int
            _DPAPI_DLLS = (crypt32, kernel32)
        return _DPAPI_DLLS


def _dpapi_protect(plaintext: bytes, *, entropy: bytes = _DPAPI_ENTROPY) -> bytes:
    crypt32, kernel32 = _get_dpapi_dlls()

    in_blob, in_buf = _make_blob(plaintext)
    ent_blob, ent_buf = _make_blob(entropy)
    out_blob = _DataBlob()
    try:
        ok = crypt32.CryptProtectData(
            ctypes.byref(in_blob),
            None,
            ctypes.byref(ent_blob),
            None,
            None,
            _CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out_blob),
        )
        if not ok:
            err = ctypes.get_last_error()
            raise RuntimeError(f"CryptProtectData failed (winerr={err})")
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(out_blob.pbData)
        ctypes.memset(in_buf, 0, len(in_buf))
        ctypes.memset(ent_buf, 0, len(ent_buf))


def _dpapi_unprotect(ciphertext: bytes, *, entropy: bytes = _DPAPI_ENTROPY) -> bytes:
    crypt32, kernel32 = _get_dpapi_dlls()

    in_blob, in_buf = _make_blob(ciphertext)
    ent_blob, ent_buf = _make_blob(entropy)
    out_blob = _DataBlob()
    try:
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(in_blob),
            None,
            ctypes.byref(ent_blob),
            None,
            None,
            _CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out_blob),
        )
        if not ok:
            err = ctypes.get_last_error()
            raise RuntimeError(f"CryptUnprotectData failed (winerr={err})")
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            if out_blob.cbData:
                ctypes.memset(out_blob.pbData, 0, out_blob.cbData)
            kernel32.LocalFree(out_blob.pbData)
        ctypes.memset(in_buf, 0, len(in_buf))
        ctypes.memset(ent_buf, 0, len(ent_buf))


@dataclass(frozen=True, slots=True)
class _CookieEntry:
    name: str
    value: str
    domain: str
    path: str = "/"
    secure: bool = True
    http_only: bool = False
    expires: float | None = None


class JavdbSessionStore:
    """Thread-safe RAM-first cookie jar strictly scoped to official JavDB hosts."""

    def __init__(
        self,
        *,
        dpapi_file: Path | str | None = None,
        persist_dpapi: bool = False,
    ) -> None:
        self._lock = threading.RLock()
        self._dpapi_file: Path | None = Path(dpapi_file) if dpapi_file is not None else None
        self._persist_dpapi: bool = bool(persist_dpapi)
        self._cookies: dict[tuple[str, str, str], _CookieEntry] = {}
        self._account_hint: str = ""
        self._api_token: str = ""
        self._api_device_uuid: str = ""
        self._web_authenticated: bool = False
        self._web_auth_revoked: bool = False
        self._web_user_label: str = ""
        self._preferred_site_base_url: str = ""
        self._dpapi_cache_key: tuple[str, int, int] | None = None
        self._dpapi_cache_snapshot: tuple[str, tuple[_CookieEntry, ...]] | None = None
        self._dpapi_ram_dirty: bool = False

    def __repr__(self) -> str:
        with self._lock:
            self._prune_expired_unlocked()
            count = len(self._cookies)
            authed = (
                self._has_session_cookie_unlocked()
                or self._has_web_authenticated_session_unlocked()
                or bool(self._api_token)
            )
            persist = self._persist_dpapi
        return f"JavdbSessionStore(cookies={count}, authenticated={authed}, persist_dpapi={persist})"

    __str__ = __repr__

    def _invalidate_dpapi_cache_unlocked(self) -> None:
        self._dpapi_cache_key = None
        self._dpapi_cache_snapshot = None
        self._dpapi_ram_dirty = False

    def _apply_snapshot_unlocked(
        self, snapshot: tuple[str, tuple[_CookieEntry, ...]]
    ) -> None:
        account_hint, entries = snapshot
        now = time.time()
        self._cookies.clear()
        self._account_hint = account_hint
        for entry in entries:
            if entry.expires is not None and entry.expires > 0 and entry.expires < now:
                continue
            self._cookies[(entry.domain, entry.path, entry.name)] = entry
        self._dpapi_ram_dirty = False

    def _prune_expired_unlocked(self, now: float | None = None) -> bool:
        if not self._cookies:
            return False
        ts = time.time() if now is None else now
        expired_keys = [
            key
            for key, entry in self._cookies.items()
            if entry.expires is not None and entry.expires > 0 and entry.expires < ts
        ]
        for key in expired_keys:
            self._cookies.pop(key, None)
        return bool(expired_keys)

    def _set_cookie_unlocked(
        self,
        name: str,
        value: str,
        domain: str = "javdb.com",
        *,
        path: str = "/",
        secure: bool = True,
        http_only: bool = False,
        expires: float | None = None,
        _auto_save: bool = True,
    ) -> bool:
        norm_domain = _normalize_domain(domain)
        if norm_domain is None:
            return False

        if not isinstance(name, str) or not name or _RE_BAD_COOKIE_NAME.search(name) is not None:
            return False

        if not isinstance(value, str) or _has_control_chars(value):
            return False

        if not isinstance(path, str) or _has_control_chars(path):
            return False
        norm_path = path.strip() or "/"
        if not norm_path.startswith("/"):
            norm_path = "/" + norm_path

        norm_expires: float | None
        if expires is None:
            norm_expires = None
        else:
            if isinstance(expires, bool) or not isinstance(expires, (int, float)):
                return False
            if not math.isfinite(expires):
                return False
            if expires == 0:
                norm_expires = None
            elif expires < time.time():
                key = (norm_domain, norm_path, name)
                removed = self._cookies.pop(key, None) is not None
                if removed:
                    self._dpapi_ram_dirty = True
                    if _auto_save and self._persist_dpapi and self._dpapi_file is not None:
                        self.save_dpapi()
                return False
            else:
                norm_expires = float(expires)

        key = (norm_domain, norm_path, name)
        # Re-insert so dictionary order tracks most recent update.
        self._cookies.pop(key, None)
        self._cookies[key] = _CookieEntry(
            name=name,
            value=value,
            domain=norm_domain,
            path=norm_path,
            secure=bool(secure),
            http_only=bool(http_only),
            expires=norm_expires,
        )
        if name.lower() in _PERSISTENT_LOGIN_COOKIE_NAMES and value.strip():
            self._web_auth_revoked = False
        self._dpapi_ram_dirty = True
        if _auto_save and self._persist_dpapi and self._dpapi_file is not None:
            self.save_dpapi()
        return True

    def set_cookie(
        self,
        name: str,
        value: str,
        domain: str = "javdb.com",
        *,
        path: str = "/",
        secure: bool = True,
        http_only: bool = False,
        expires: float | None = None,
    ) -> bool:
        with self._lock:
            return self._set_cookie_unlocked(
                name,
                value,
                domain,
                path=path,
                secure=secure,
                http_only=http_only,
                expires=expires,
                _auto_save=True,
            )

    def remove_cookie(self, name: str, *, domain: str | None = None) -> bool:
        if not isinstance(name, str) or not name or _has_control_chars(name):
            return False
        norm_domain: str | None = None
        if domain is not None:
            if not isinstance(domain, str) or _has_control_chars(domain):
                return False
            norm_domain = domain.strip().lstrip(".").lower()

        with self._lock:
            to_delete = [
                key
                for key, entry in self._cookies.items()
                if entry.name == name and (norm_domain is None or entry.domain == norm_domain)
            ]
            for key in to_delete:
                self._cookies.pop(key, None)
            if to_delete:
                self._dpapi_ram_dirty = True
                if self._persist_dpapi and self._dpapi_file is not None:
                    self.save_dpapi()
            return bool(to_delete)

    def ingest_set_cookie(self, raw_header: str, *, default_domain: str = "javdb.com") -> bool:
        if not isinstance(raw_header, str) or not raw_header or _has_control_chars(raw_header):
            return False

        header = raw_header.strip()
        if header[:11].lower() == "set-cookie:":
            header = header[11:].strip()
        if not header:
            return False

        parts = header.split(";")
        name, sep, value = parts[0].partition("=")
        if not sep:
            return False
        name = name.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
            value = value[1:-1]

        domain = default_domain
        path = "/"
        secure = False
        http_only = False
        max_age: int | None = None
        expires_ts: float | None = None

        for attr in parts[1:]:
            item = attr.strip()
            if not item:
                continue
            attr_name, has_eq, attr_val = item.partition("=")
            key = attr_name.strip().lower()
            val = attr_val.strip()
            if key == "domain" and has_eq:
                domain = val
            elif key == "path" and has_eq:
                path = val or "/"
            elif key == "secure":
                secure = True
            elif key == "httponly":
                http_only = True
            elif key == "max-age" and has_eq:
                try:
                    max_age = int(val)
                except ValueError:
                    pass
            elif key == "expires" and has_eq:
                try:
                    dt = parsedate_to_datetime(val)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    expires_ts = dt.timestamp()
                except (TypeError, ValueError, OverflowError):
                    pass

        norm_domain = _normalize_domain(domain)
        if norm_domain is None:
            return False

        now = time.time()
        if max_age is not None:
            if max_age <= 0:
                self.remove_cookie(name, domain=norm_domain)
                return False
            final_expires: float | None = now + max_age
        elif expires_ts is not None:
            if expires_ts <= now:
                self.remove_cookie(name, domain=norm_domain)
                return False
            final_expires = expires_ts
        else:
            final_expires = None

        return self.set_cookie(
            name,
            value,
            norm_domain,
            path=path,
            secure=secure,
            http_only=http_only,
            expires=final_expires,
        )

    def import_netscape_cookies(self, raw_text: str) -> int:
        if not isinstance(raw_text, str) or not raw_text.strip():
            return 0

        text = raw_text.lstrip("\ufeff")
        lines = text.splitlines()
        accepted = 0
        saw_tab_row = False
        non_comment_lines: list[str] = []

        with self._lock:
            for raw_line in lines:
                stripped = raw_line.strip()
                if not stripped:
                    continue

                if stripped[:10].lower() == "#httponly_":
                    http_only = True
                    data_line = stripped[10:]
                elif stripped.startswith("#"):
                    continue
                else:
                    http_only = False
                    data_line = stripped

                if "\t" in data_line:
                    saw_tab_row = True
                    cols = data_line.split("\t")
                    if len(cols) != 7:
                        continue
                    domain, _flag, path, secure_s, exp_s, name, value = cols
                    try:
                        exp_num = float(exp_s.strip())
                    except ValueError:
                        continue
                    if not math.isfinite(exp_num):
                        continue
                    expires = None if exp_num == 0 else exp_num
                    secure = secure_s.strip().upper() == "TRUE"
                    if self._set_cookie_unlocked(
                        name,
                        value,
                        domain,
                        path=path,
                        secure=secure,
                        http_only=http_only,
                        expires=expires,
                        _auto_save=False,
                    ):
                        accepted += 1
                else:
                    non_comment_lines.append(stripped)

            if not saw_tab_row and len(non_comment_lines) == 1:
                header_line = non_comment_lines[0]
                if header_line[:7].lower() == "cookie:":
                    header_line = header_line[7:].strip()
                for pair in header_line.split(";"):
                    item = pair.strip()
                    if "=" not in item:
                        continue
                    name, _, value = item.partition("=")
                    if self._set_cookie_unlocked(
                        name.strip(),
                        value.strip(),
                        "javdb.com",
                        path="/",
                        secure=True,
                        http_only=False,
                        expires=None,
                        _auto_save=False,
                    ):
                        accepted += 1

            if accepted > 0 and self._persist_dpapi and self._dpapi_file is not None:
                self.save_dpapi()

        return accepted

    def cookie_header_for(self, url: str) -> str:
        if not isinstance(url, str) or not url or len(url) > _MAX_URL_LENGTH:
            return ""
        if _RE_BAD_URL_CHARS.search(url) is not None:
            return ""
        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError:
            return ""

        if parts.scheme.lower() != "https":
            return ""
        host = (parts.hostname or "").lower()
        if not host or not is_official_site_host(host):
            return ""
        if parts.username is not None or parts.password is not None or "@" in parts.netloc:
            return ""
        if port is not None and port != 443:
            return ""

        req_path = parts.path or "/"
        with self._lock:
            if not self._cookies:
                return ""
            self._prune_expired_unlocked()
            matching = [
                (idx, entry)
                for idx, entry in enumerate(self._cookies.values())
                if _domain_matches(entry.domain, host) and _path_matches(entry.path, req_path)
            ]

        if not matching:
            return ""

        # Prefer exact host, then same canonical host (www vs bare), then other official mirrors,
        # breaking ties by longer path and most recent update.
        req_canonical = _canonical_domain(host)

        def _match_rank(pair: tuple[int, _CookieEntry]) -> tuple[int, int, int]:
            idx, entry = pair
            if entry.domain == host:
                dom_rank = 0
            elif _canonical_domain(entry.domain) == req_canonical:
                dom_rank = 1
            else:
                dom_rank = 2
            return (dom_rank, -len(entry.path), -idx)

        matching.sort(key=_match_rank)
        seen_names: set[str] = set()
        selected: list[tuple[int, _CookieEntry]] = []
        for idx, entry in matching:
            if entry.name in seen_names:
                continue
            seen_names.add(entry.name)
            selected.append((idx, entry))

        selected.sort(key=lambda pair: pair[0])
        return "; ".join(f"{entry.name}={entry.value}" for _, entry in selected)

    def cookie_header_for_host(self, host: str, *, path: str = "/") -> str:
        """Return Cookie header shared across official site mirrors for *host*."""
        if not isinstance(host, str) or not host or _has_control_chars(host):
            return ""
        raw = host.strip()
        if not raw:
            return ""
        if "://" in raw:
            return self.cookie_header_for(raw)
        if "/" in raw or ":" in raw or "@" in raw or any(ch.isspace() for ch in raw):
            return ""
        clean_host = raw.lower()
        if not is_official_site_host(clean_host):
            return ""
        if not isinstance(path, str) or _has_control_chars(path):
            return ""
        norm_path = path.strip() or "/"
        if not norm_path.startswith("/"):
            norm_path = "/" + norm_path
        return self.cookie_header_for(f"https://{clean_host}{norm_path}")

    def set_site_cookies(self, cookies: Mapping[str, str], host: str = SITE_HOST) -> int:
        """Bulk-store official site cookies scoped to *host* and shared across official mirrors."""
        if not isinstance(cookies, Mapping):
            return 0
        norm_host = _normalize_domain(host)
        if norm_host is None and isinstance(host, str) and "://" in host:
            base = _normalize_official_base_url(host)
            if base is not None:
                norm_host = (urlsplit(base).hostname or "").lower()
        if not norm_host:
            return 0

        accepted = 0
        with self._lock:
            for name, value in cookies.items():
                if not isinstance(name, str) or not isinstance(value, str):
                    continue
                if self._set_cookie_unlocked(
                    name.strip(),
                    value.strip(),
                    norm_host,
                    path="/",
                    secure=True,
                    http_only=False,
                    expires=None,
                    _auto_save=False,
                ):
                    accepted += 1
            if accepted > 0 and self._persist_dpapi and self._dpapi_file is not None:
                self.save_dpapi()
        return accepted

    def cookies_dict(self) -> dict[str, str]:
        with self._lock:
            self._prune_expired_unlocked()
            return {entry.name: entry.value for entry in self._cookies.values()}

    def site_cookies_dict(self) -> dict[str, str]:
        """Return active official-site cookies as a ``{name: value}`` dictionary."""
        return self.cookies_dict()

    def all_cookies(self) -> list[_CookieEntry]:
        """Return all active cookie entries with full metadata (domain, path, secure, etc.)."""
        with self._lock:
            self._prune_expired_unlocked()
            return list(self._cookies.values())

    def cookie_names(self) -> tuple[str, ...]:
        """Return active cookie names in insertion order without exposing values."""
        with self._lock:
            self._prune_expired_unlocked()
            return tuple(dict.fromkeys(entry.name for entry in self._cookies.values()))

    def _has_session_cookie_unlocked(self) -> bool:
        for entry in self._cookies.values():
            if not entry.value.strip():
                continue
            low = entry.name.lower()
            if low in _SESSION_COOKIE_NAMES or any(tok in low for tok in _SESSION_NAME_TOKENS):
                return True
        return False

    def _has_persistent_login_cookie_unlocked(self) -> bool:
        for entry in self._cookies.values():
            if not entry.value.strip():
                continue
            if entry.name.lower() in _PERSISTENT_LOGIN_COOKIE_NAMES:
                return True
        return False

    def _has_web_authenticated_session_unlocked(self) -> bool:
        if self._web_authenticated:
            return True
        if self._web_auth_revoked:
            return False
        return self._has_persistent_login_cookie_unlocked()

    def has_session_cookie(self) -> bool:
        with self._lock:
            self._prune_expired_unlocked()
            return self._has_session_cookie_unlocked()

    def set_web_authenticated(
        self,
        authenticated: bool,
        *,
        user_label: str = "",
        site_base_url: str = "",
    ) -> None:
        """Record verified web-authenticated state, optional display label, and official mirror."""
        flag = bool(authenticated)
        clean_label = _sanitize_account_hint(user_label)
        norm_base = _normalize_official_base_url(site_base_url) if site_base_url else None
        with self._lock:
            if flag:
                self._web_authenticated = True
                self._web_auth_revoked = False
                if clean_label:
                    self._web_user_label = clean_label
                    self._account_hint = clean_label
            else:
                self._web_authenticated = False
                self._web_auth_revoked = True
                self._web_user_label = ""
            if norm_base is not None:
                self._preferred_site_base_url = norm_base

    def has_web_authenticated_session(self) -> bool:
        """Return True iff the session holds a verified web login or persistent login cookie."""
        with self._lock:
            self._prune_expired_unlocked()
            return self._has_web_authenticated_session_unlocked()

    def web_user_label(self) -> str:
        """Return the display label captured for the active web-authenticated session."""
        with self._lock:
            return self._web_user_label

    def set_preferred_site_base_url(self, url: str) -> None:
        """Store a validated official HTTPS base URL (``https://<mirror>``) or clear when empty."""
        if not isinstance(url, str):
            return
        if not url.strip():
            with self._lock:
                self._preferred_site_base_url = ""
            return
        norm = _normalize_official_base_url(url)
        if norm is None:
            return
        with self._lock:
            self._preferred_site_base_url = norm

    def preferred_site_base_url(self) -> str:
        """Return preferred official site base URL, falling back to registered mirror or SITE_BASE_URL."""
        with self._lock:
            if self._preferred_site_base_url:
                return self._preferred_site_base_url
        hosts = allowed_site_hosts()
        if hosts:
            return f"https://{hosts[0]}"
        return SITE_BASE_URL

    @property
    def is_authenticated(self) -> bool:
        """Return True when either an API token or a web-authenticated session is active."""
        with self._lock:
            self._prune_expired_unlocked()
            return bool(self._api_token) or self._has_web_authenticated_session_unlocked()

    @property
    def account_hint(self) -> str:
        with self._lock:
            return self._account_hint

    def set_account_hint(self, hint: str) -> None:
        clean = _sanitize_account_hint(hint)
        with self._lock:
            if self._account_hint == clean:
                return
            self._account_hint = clean
            self._dpapi_ram_dirty = True
            if self._persist_dpapi and self._dpapi_file is not None:
                self.save_dpapi()

    def save_dpapi(self, path: Path | str | None = None) -> Path:
        with self._lock:
            target = Path(path) if path is not None else self._dpapi_file
            if target is None:
                raise ValueError("dpapi_file path is not configured")
            target = Path(target)
            if target.is_symlink():
                raise RuntimeError("Refusing to write DPAPI session file to a symlink")

            self._prune_expired_unlocked()
            self._invalidate_dpapi_cache_unlocked()
            payload = {
                "v": 1,
                "account_hint": self._account_hint,
                "cookies": [
                    {
                        "name": entry.name,
                        "value": entry.value,
                        "domain": entry.domain,
                        "path": entry.path,
                        "secure": entry.secure,
                        "http_only": entry.http_only,
                        "expires": entry.expires,
                    }
                    for entry in self._cookies.values()
                ],
            }

            plaintext = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
                "utf-8"
            )
            ciphertext = _dpapi_protect(plaintext)
            blob = _DPAPI_MAGIC + ciphertext

            target.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = target.parent / f".{target.name}.{secrets.token_hex(8)}.tmp"
            replaced = False
            try:
                with tmp_path.open("xb") as fh:
                    fh.write(blob)
                    fh.flush()
                    os.fsync(fh.fileno())
                if target.is_symlink():
                    raise RuntimeError("Refusing to write DPAPI session file to a symlink")
                os.replace(tmp_path, target)
                replaced = True
            finally:
                if not replaced:
                    try:
                        tmp_path.unlink(missing_ok=True)
                    except OSError:
                        pass

            return target

    def load_dpapi(self, path: Path | str | None = None) -> bool:
        with self._lock:
            target = Path(path) if path is not None else self._dpapi_file
            if target is None:
                return False
            target = Path(target)
            cache_path = _normalize_cache_path(target)

            try:
                st = target.lstat()
            except OSError:
                if self._dpapi_cache_key is not None and self._dpapi_cache_key[0] == cache_path:
                    self._invalidate_dpapi_cache_unlocked()
                return False

            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                if self._dpapi_cache_key is not None and self._dpapi_cache_key[0] == cache_path:
                    self._invalidate_dpapi_cache_unlocked()
                return False

            if st.st_size <= len(_DPAPI_MAGIC) or st.st_size > _MAX_DPAPI_FILE_BYTES:
                if self._dpapi_cache_key is not None and self._dpapi_cache_key[0] == cache_path:
                    self._invalidate_dpapi_cache_unlocked()
                return False

            cache_key = (cache_path, st.st_mtime_ns, st.st_size)
            if cache_key == self._dpapi_cache_key and self._dpapi_cache_snapshot is not None:
                if self._dpapi_ram_dirty:
                    self._apply_snapshot_unlocked(self._dpapi_cache_snapshot)
                else:
                    self._prune_expired_unlocked()
                return True

            self._invalidate_dpapi_cache_unlocked()

            try:
                raw = target.read_bytes()
            except OSError:
                return False

            if len(raw) <= len(_DPAPI_MAGIC) or len(raw) > _MAX_DPAPI_FILE_BYTES:
                return False
            if not raw.startswith(_DPAPI_MAGIC):
                return False

            try:
                plaintext = _dpapi_unprotect(raw[len(_DPAPI_MAGIC) :])
                data = json.loads(plaintext.decode("utf-8"))
            except (RuntimeError, OSError, UnicodeDecodeError, ValueError):
                return False

            if not isinstance(data, dict) or data.get("v") != 1:
                return False
            raw_cookies = data.get("cookies")
            if not isinstance(raw_cookies, list):
                return False

            account_hint = _sanitize_account_hint(data.get("account_hint", ""))
            self._cookies.clear()
            self._account_hint = account_hint
            for row in raw_cookies:
                if not isinstance(row, dict):
                    continue
                self._set_cookie_unlocked(
                    row.get("name", ""),
                    row.get("value", ""),
                    row.get("domain", ""),
                    path=row.get("path", "/"),
                    secure=bool(row.get("secure", True)),
                    http_only=bool(row.get("http_only", False)),
                    expires=row.get("expires"),
                    _auto_save=False,
                )

            if len(raw) == st.st_size:
                self._dpapi_cache_key = cache_key
                self._dpapi_cache_snapshot = (self._account_hint, tuple(self._cookies.values()))
            self._dpapi_ram_dirty = False
            return True

    def clear(self, *, remove_dpapi_file: bool = False) -> None:
        with self._lock:
            self._cookies.clear()
            self._account_hint = ""
            self._api_token = ""
            self._api_device_uuid = ""
            self._web_authenticated = False
            self._web_auth_revoked = False
            self._web_user_label = ""
            self._invalidate_dpapi_cache_unlocked()
            dpapi_file = self._dpapi_file
            if remove_dpapi_file and dpapi_file is not None:
                try:
                    dpapi_file.unlink(missing_ok=True)
                except OSError:
                    pass

    # ------------------------------------------------------------- mobile API
    # RAM-only storage for the official mobile-API account token.  Like the
    # workspace cookies above, it is never written to disk in any form and is
    # wiped by ``clear()`` together with the rest of the session.
    def set_api_auth(self, token: str, *, device_uuid: str = "", account_hint: str = "") -> None:
        with self._lock:
            self._api_token = str(token or "").strip()
            uuid_text = str(device_uuid or "").strip()
            if uuid_text:
                self._api_device_uuid = uuid_text
            hint = str(account_hint or "").strip()
            if hint:
                self._account_hint = hint

    def api_token(self) -> str:
        with self._lock:
            return self._api_token

    def api_device_uuid(self) -> str:
        with self._lock:
            return self._api_device_uuid

    def set_device_uuid(self, device_uuid: str) -> None:
        """Prime the stable device identity from persisted credentials (RAM-only, additive)."""
        with self._lock:
            text = str(device_uuid or "").strip()
            if text:
                self._api_device_uuid = text

    def has_api_token(self) -> bool:
        with self._lock:
            return bool(self._api_token)

    def clear_api_auth(self) -> None:
        """Clear the API token while keeping the stable device UUID identity."""
        with self._lock:
            self._api_token = ""


JavdbSession = JavdbSessionStore


__all__ = [
    "ALLOWED_SITE_HOSTS",
    "JavdbSession",
    "JavdbSessionStore",
    "redact_sensitive_text",
]
