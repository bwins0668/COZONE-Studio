"""Ephemeral, owner-restricted secret header storage for browser download takeovers.

Keeping transient Cookie / Authorization headers out of serialized TaskSpec
``options.media`` preserves ``clean_media_payload`` invariants (secret headers
never persist in ``tasks.json`` or worker CLI strings) while letting worker
subprocesses authenticate CDN downloads triggered from Sniff Studio or the
browser companion extension.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import time
from pathlib import Path

from .settings import app_dir, atomic_write_text

_TOKEN_RX = re.compile(r"^[0-9a-f]{32}$")
_SECRET_HEADER_NAMES = frozenset({"cookie", "authorization", "proxy-authorization"})
_HEADER_NAME_RX = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_TTL_SECONDS = 24 * 3600


def _store_dir() -> Path:
    d = app_dir() / "takeover"
    d.mkdir(parents=True, exist_ok=True)
    return d


def is_secret_header_name(name: str) -> bool:
    return str(name or "").strip().casefold().replace("_", "-") in _SECRET_HEADER_NAMES


def _prune_expired(root: Path, now: float | None = None) -> None:
    cur = time.time() if now is None else now
    try:
        for p in root.iterdir():
            if p.suffix != ".json":
                continue
            try:
                if cur - p.stat().st_mtime > _TTL_SECONDS:
                    p.unlink(missing_ok=True)
            except OSError:
                continue
    except OSError:
        pass


def save_takeover_secrets(headers: dict[str, str]) -> str:
    """Persist validated secret headers under an unguessable hex token."""
    clean: dict[str, str] = {}
    for k, v in (headers or {}).items():
        if not isinstance(k, str) or not isinstance(v, str):
            continue
        name = k.strip()
        if not name or not _HEADER_NAME_RX.fullmatch(name):
            continue
        if any(c in v for c in "\r\n\0") or not v.strip():
            continue
        clean[name] = v.strip()
    if not clean:
        return ""
    root = _store_dir()
    _prune_expired(root)
    token = secrets.token_hex(16)
    target = root / f"{token}.json"
    atomic_write_text(target, json.dumps({"ts": int(time.time()), "headers": clean}, ensure_ascii=False))
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    return token


def load_takeover_secrets(token: str, *, consume: bool = False) -> dict[str, str]:
    """Load secret headers by token; returns {} when missing, malformed, or expired."""
    tok = str(token or "").strip().lower()
    if not _TOKEN_RX.fullmatch(tok):
        return {}
    path = _store_dir() / f"{tok}.json"
    if not path.is_file():
        return {}
    try:
        if time.time() - path.stat().st_mtime > _TTL_SECONDS:
            path.unlink(missing_ok=True)
            return {}
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    finally:
        if consume:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
    hdrs = raw.get("headers") if isinstance(raw, dict) else None
    if not isinstance(hdrs, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in hdrs.items():
        if isinstance(k, str) and isinstance(v, str) and _HEADER_NAME_RX.fullmatch(k) and not any(c in v for c in "\r\n\0"):
            out[k] = v
    return out
