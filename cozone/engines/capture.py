"""Structure-only samples of the answers a logged-in listing gets (v0.11), for replaying them offline later.

The logged-in paths (抖音 ``aweme/post`` pages, 小红书 ``user_posted`` / ``user/me`` / ``user/otherinfo`` seen by
the hidden browser) cannot be tested here: no account may be used.  When the user runs them, :func:`record`
keeps what the answer *looked like* -- never what it said:

* HTTP status, the key tree, the type of every value, list lengths (and the merged shape of the first items);
* values only for a short whitelist of enum-like keys (``code``, ``has_more``, ``type`` ...) and only when they
  are small numbers / booleans / short ASCII words;
* never an id, token, ``xsec_token``, nickname, URL, cookie or any other free text: strings are reduced to
  ``"str"``; keys that look like ids (``noteDetailMap`` is keyed by note id) become ``"<key>"``.

Files: ``<app_dir>/captures/<platform>/<YYYYMMDD-HHMMSS>-<n>_<endpoint>.json`` = ``{"platform", "endpoint",
"status", "at", "shape"}``.  One file per new shape of an endpoint in this process; at most :data:`KEEP` files
per platform (oldest removed).  ``OG_CAPTURE=0`` turns it off.  Never raises.  Included in the diagnostics
bundle (core/diagnostics.py).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Optional

KEEP = 40                       # files per platform
MAX_DEPTH = 14
MAX_KEYS = 80                   # keys per object kept in the shape
MAX_ITEMS = 3                   # list items merged into the item shape
# keys whose small values are enums worth keeping (status codes, flags, media types)
ENUM_KEYS = frozenset({
    "code", "status_code", "success", "has_more", "hasMore", "guest", "loggedIn", "type", "media_type",
    "aweme_type", "is_top", "sticky", "result", "error_code", "status", "format", "is_h265", "isLogin",
})
_ENUM_STR = re.compile(r"[A-Za-z][A-Za-z0-9_.\-]{0,23}")
_KEY_OK = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,40}")
_HEXISH = re.compile(r"[0-9a-fA-F]{12,}|\d{6,}")
_ENDPOINT_OK = re.compile(r"[a-z0-9_]{1,40}")

_lock = threading.Lock()
_seen: set[str] = set()         # (platform, endpoint, shape hash) written by this process
_seq = 0


def enabled() -> bool:
    return os.environ.get("OG_CAPTURE", "1").strip().lower() not in ("0", "false", "no", "off")


def captures_dir() -> Path:
    from ..core.settings import app_dir

    return app_dir() / "captures"


def _key(k: Any) -> str:
    s = str(k)
    if not _KEY_OK.fullmatch(s) or _HEXISH.search(s):
        return "<key>"
    return s


def _enum_value(v: Any) -> Any:
    """The value itself when it is a safe enum (bool / small int / short ASCII word), else None."""
    if isinstance(v, bool):
        return v
    if isinstance(v, int) and -100000 <= v <= 100000:
        return v
    if isinstance(v, str) and _ENUM_STR.fullmatch(v) and not _HEXISH.search(v) and "http" not in v.lower():
        return v
    return None


def _type(v: Any) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, int):
        return "int"
    if isinstance(v, float):
        return "float"
    if isinstance(v, str):
        return "str" if v else "str:empty"
    return type(v).__name__


def _merge(a: Any, b: Any) -> Any:
    """Union of two shapes (dict keys merged, different leaf types joined with '|')."""
    if a == b:
        return a
    if isinstance(a, dict) and isinstance(b, dict):
        if "{}" in a and "{}" in b:
            keys = dict(a["{}"])
            for k, v in b["{}"].items():
                keys[k] = _merge(keys[k], v) if k in keys else v
            return {"{}": dict(sorted(keys.items())[:MAX_KEYS])}
        if "[]" in a and "[]" in b:
            return {"[]": max(a["[]"], b["[]"]), "item": _merge(a.get("item"), b.get("item"))}
    if a is None:
        return b
    if b is None:
        return a
    parts = sorted(set(str(a).split("|")) | set(str(b).split("|"))) if isinstance(a, str) and isinstance(b, str) \
        else ["mixed"]
    return "|".join(parts)


def shape(v: Any, key: str = "", depth: int = 0) -> Any:
    """The structure of ``v`` (see the module docstring).  Leaves: a type name, or ``{"=": value}`` for an enum
    key with a safe value."""
    if depth > MAX_DEPTH:
        return "…"
    if isinstance(v, dict):
        out = {}
        for k in list(v)[:MAX_KEYS]:
            kk = _key(k)
            s = shape(v[k], kk, depth + 1)
            out[kk] = _merge(out[kk], s) if kk in out else s
        return {"{}": dict(sorted(out.items()))}
    if isinstance(v, (list, tuple)):
        item = None
        for x in list(v)[:MAX_ITEMS]:
            s = shape(x, key, depth + 1)
            item = s if item is None else _merge(item, s)
        return {"[]": len(v), "item": item}
    if key in ENUM_KEYS:
        ev = _enum_value(v)
        if ev is not None:
            return {"=": ev}
    return _type(v)


def _endpoint(name: str) -> str:
    s = re.sub(r"[^a-z0-9_]+", "_", str(name or "").lower()).strip("_")[:40]
    return s if _ENDPOINT_OK.fullmatch(s or "") else "api"


def _prune(folder: Path) -> None:
    try:
        files = sorted((p for p in folder.glob("*.json") if p.is_file()), key=lambda p: p.name)
    except OSError:
        return
    for p in files[:-KEEP] if len(files) > KEEP else []:
        try:
            p.unlink()
        except OSError:
            pass


def record(platform: str, endpoint: str, status: Optional[int], body: Any) -> Optional[Path]:
    """Write the shape of one answer (once per new shape of this endpoint in this process).  Returns the file,
    or None (off, a shape seen already, or the write failed).  Never raises."""
    global _seq
    try:
        if not enabled():
            return None
        plat = _endpoint(platform)
        ep = _endpoint(endpoint)
        sh = shape(body)
        try:
            st = int(status) if status is not None else None
        except (TypeError, ValueError):
            st = None
        sig = hashlib.sha1(json.dumps([plat, ep, st, sh], sort_keys=True, ensure_ascii=False).encode("utf-8"))
        sig = sig.hexdigest()[:16]
        with _lock:
            if sig in _seen:
                return None
            _seen.add(sig)
            _seq += 1
            n = _seq
        folder = captures_dir() / plat
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid() % 100000}{n:03d}_{ep}.json"
        data = {"platform": plat, "endpoint": ep, "status": st, "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "shape": sh}
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), "utf-8")
        os.replace(tmp, path)
        _prune(folder)
        return path
    except Exception:  # noqa: BLE001 - a sample must never break a download
        return None


def reset() -> None:
    """Forget which shapes were written (tests)."""
    with _lock:
        _seen.clear()


__all__ = ["record", "shape", "enabled", "captures_dir", "reset", "KEEP", "ENUM_KEYS"]
