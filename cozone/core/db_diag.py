"""Structured step log of the isolated workspace (v0.89.1): every step of the chain is visible in app.log.

``log_step(chain, step, ok, detail)`` writes one redacted line through the ``cozone.db`` logger (INFO, or
WARNING when the step failed).  It never raises: diagnostics must not break the chain they observe.

What can never reach the log: credentials, tokens, account names, e-mail addresses, URL paths and URL query
strings (a URL keeps scheme + host).  ``describe_shape`` turns a payload into its structure (keys, types, list
lengths) without any value, for field reports of undocumented responses.

No GUI import (the portal's lazy-import boundary).
"""
from __future__ import annotations

import logging
import math
import re
import threading
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from .javdb_session import redact_sensitive_text

__all__ = ["log_step", "describe_shape", "scrub", "register_secret", "forget_secrets", "shutdown"]

LOGGER_NAME = "cozone.db"
MAX_LINE = 400
_MASK = "[REDACTED]"
_MAX_SECRETS = 32

_log = logging.getLogger(LOGGER_NAME)
_lock = threading.Lock()
_secrets: dict[str, None] = {}

_RE_KV = re.compile(
    r"(?i)([\"']?\b[\w-]*(?:password|passwd|pwd|token|username|account|authorization|e-?mail|secret|device_uuid)"
    r"[\"']?\s*[:=]\s*)(\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'|[^\s,;}\])&]+)"
)
_RE_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{6,}(?:\.[A-Za-z0-9_-]+){1,2}")
_RE_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_RE_URL = re.compile(r"(?i)\b([a-z][a-z0-9+.-]{1,12})://([^\s\"'<>]+)")
_RE_MAGNET = re.compile(r"(?i)\bmagnet:\?[^\s\"'<>]+")
# requests/urllib3 error text spells the path apart from the host
_RE_URLLIB3_PATH = re.compile(r"(?i)(with url:\s*)(\S+)")
_RE_CONTROL = re.compile(r"[\x00-\x1f\x7f\u2028\u2029]+")


def _mask_url(m: re.Match[str]) -> str:
    try:
        host = urlsplit(f"{m.group(1)}://{m.group(2)}").hostname or ""
    except ValueError:
        host = ""
    return f"{m.group(1)}://{host or _MASK}"


def scrub(text: Any) -> str:
    """One redacted line (no length cap)."""
    raw = "" if text is None else str(text)
    with _lock:
        live = sorted(_secrets, key=len, reverse=True)
    for secret in live:
        raw = raw.replace(secret, _MASK)
    raw = redact_sensitive_text(raw)
    raw = _RE_MAGNET.sub("magnet:" + _MASK, raw)
    raw = _RE_URL.sub(_mask_url, raw)
    raw = _RE_URLLIB3_PATH.sub(r"\1" + _MASK, raw)
    raw = _RE_KV.sub(r"\1" + _MASK, raw)
    raw = _RE_JWT.sub(_MASK, raw)
    raw = _RE_EMAIL.sub(_MASK, raw)
    return _RE_CONTROL.sub(" ", raw).strip()


def log_step(chain: str, step: str, ok: bool = True, detail: Any = "") -> None:
    """Write one step line; never raises."""
    try:
        line = f"[{scrub(chain)}] {scrub(step)} {'ok' if ok else 'FAIL'}"
        extra = scrub(detail)
        if extra:
            line += f" | {extra}"
        if len(line) > MAX_LINE:
            line = line[: MAX_LINE - 1] + "…"
        _log.log(logging.INFO if ok else logging.WARNING, "%s", line)
    except Exception:  # noqa: BLE001 - diagnostics never break the observed chain
        pass


def _entropy(text: str) -> float:
    return -sum(
        (n / len(text)) * math.log2(n / len(text)) for n in (text.count(c) for c in set(text))
    )


def _shape_key(key: Any) -> str:
    text = str(key)
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,31}", text) is None:
        # numeric source ids ("1", "2") are structure; anything else odd is collapsed
        return text if re.fullmatch(r"\d{1,2}", text) else "<key>"
    if "_" not in text and len(text) >= 5 and any(c.isdigit() for c in text) and _entropy(text) > 2.0:
        return "<key>"
    if "_" not in text and len(text) >= 16 and _entropy(text) > 3.3:
        return "<key>"
    return text


def _shape(value: Any, depth: int) -> Any:
    if isinstance(value, str):
        if "://" in value:
            try:
                return f"url:{urlsplit(value).hostname or '?'}"
            except ValueError:
                return "url:?"
        return "str"
    if isinstance(value, Mapping):
        if depth <= 0:
            return f"dict[{len(value)}]"
        return {_shape_key(k): _shape(v, depth - 1) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        kind = f"list[{len(value)}]"
        if not value or depth <= 0:
            return kind
        return {kind: _shape(next(iter(value)), depth - 1)}
    return type(value).__name__


def describe_shape(value: Any, depth: int = 4) -> Any:
    """Structure of ``value`` (keys, types, list lengths; URL hosts), without any value.  Never raises."""
    try:
        return _shape(value, max(0, min(int(depth), 4)))
    except Exception:  # noqa: BLE001
        return "?"


def register_secret(text: Any) -> None:
    """Mask ``text`` in every later line (RAM only; FIFO eviction at capacity)."""
    try:
        clean = str(text or "").strip()
        if len(clean) >= 4:
            with _lock:
                if clean in _secrets:
                    _secrets.pop(clean, None)
                elif len(_secrets) >= _MAX_SECRETS:
                    oldest = next(iter(_secrets))
                    _secrets.pop(oldest, None)
                _secrets[clean] = None
    except Exception:  # noqa: BLE001
        pass


def forget_secrets() -> None:
    with _lock:
        _secrets.clear()


def shutdown() -> None:
    """Idempotent: drop the live secrets."""
    forget_secrets()
