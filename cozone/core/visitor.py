"""Anonymous visitor identity (匿名访客身份) kept between tasks.

Platforms hand anonymous browsers device / visitor cookies (B站 ``buvid3`` / ``buvid4`` / ``b_nut`` /
``bili_ticket``, 微博's visitor ``SUB`` / ``SUBP``, 抖音 / TikTok ``ttwid``, 小红书 ``a1`` ...).  A real
browser keeps them for weeks; a brand-new identity on every task is a strong "bot" signal (B站 answers
it with HTTP 412 / code -352).  This module keeps a small per-platform allow-list of such cookies in
``%APPDATA%\\COZONE\\visitor\\<platform>.json`` so the next task starts as the same visitor.

Rules
* Anonymous tasks only: a task that sends the user's own login cookies never loads or saves a visitor
  identity (``engines.base.make_session`` decides), so the two are never mixed.
* Only the allow-listed cookie *names* of :data:`VISITOR_COOKIES` are stored -- never a login cookie
  (no ``SESSDATA``, ``sessionid``, ``auth_token`` ...).
* Expiry: a cookie past its own expiry is dropped on load; a whole identity older than
  :data:`MAX_AGE` (default 30 days, counted from when its primary cookie first appeared) is dropped.
* :func:`forget` drops a platform's identity when the platform rejects it (e.g. B站 412 / -352 while a
  stored identity was in use); a session still holding that rejected identity is not saved again at
  exit, while a fresh identity acquired afterwards is.
* Saving: :func:`track` (called by ``make_session``) remembers the session's cookie jar and
  :func:`flush` saves every tracked jar at interpreter exit (``atexit``) -- worker processes exit
  normally after their task.  Engines may also call :func:`remember` / :func:`remember_cookies`
  directly (e.g. for gallery-dl's own session).
* Writes are atomic (temp file + ``os.replace``) and failure-tolerant: any I/O or parse problem means
  "no identity".  Concurrent workers of one platform may race; the last writer wins, which is fine
  for visitor cookies.  Cookie values are never logged.
* ``OG_VISITOR=0`` turns the whole mechanism off (the offline test suite does this in conftest).
"""
from __future__ import annotations

import atexit
import http.cookiejar
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Optional

ENV_SWITCH = "OG_VISITOR"
FORMAT_VERSION = 1
DEFAULT_MAX_AGE = 30 * 86400.0
MAX_COOKIES = 64                    # per platform file
MAX_VALUE_LEN = 4096
MAX_TRACKED = 64                    # cookie jars remembered for the exit flush (oldest dropped first)

# per platform: the cookies that make up an anonymous visitor identity (never a login cookie)
VISITOR_COOKIES: dict[str, frozenset[str]] = {
    "bilibili": frozenset({"buvid3", "buvid4", "b_nut", "_uuid", "buvid_fp", "bili_ticket",
                           "bili_ticket_expires"}),
    "weibo": frozenset({"SUB", "SUBP"}),
    "douyin": frozenset({"ttwid", "s_v_web_id", "msToken"}),
    "tiktok": frozenset({"ttwid", "tt_chain_token", "msToken", "tt_csrf_token"}),
    "xiaohongshu": frozenset({"a1", "webId", "gid", "abRequestId", "xsecappid"}),
}
# per platform: the cookie whose value *is* the identity (a new value = a new visitor)
PRIMARY: dict[str, str] = {
    "bilibili": "buvid3",
    "weibo": "SUB",
    "douyin": "ttwid",
    "tiktok": "ttwid",
    "xiaohongshu": "a1",
}
# a cookie saved without a domain is scoped to the platform's site (an empty domain would match any host)
DEFAULT_DOMAIN: dict[str, str] = {
    "bilibili": ".bilibili.com",
    "weibo": ".weibo.com",
    "douyin": ".douyin.com",
    "tiktok": ".tiktok.com",
    "xiaohongshu": ".xiaohongshu.com",
}
MAX_AGE: dict[str, float] = {}      # per-platform override of DEFAULT_MAX_AGE (seconds)

_lock = threading.Lock()
_tracked: list[tuple[str, Any, dict]] = []     # (platform, cookie jar, baseline {cookie key: value})
_rejected: dict[str, set[str]] = {}            # platform -> primary values given up via forget()
_atexit_registered = False


# ---------------------------------------------------------------- basics
def enabled() -> bool:
    return os.environ.get(ENV_SWITCH, "1").strip().lower() not in ("0", "false", "no", "off")


def supported(platform: str) -> bool:
    return platform in VISITOR_COOKIES


def visitor_dir() -> Path:
    """``%APPDATA%\\COZONE\\visitor`` (through the settings app-dir helper, so test redirects apply)."""
    from .settings import app_dir
    return app_dir() / "visitor"


def _path(platform: str) -> Path:
    return visitor_dir() / f"{platform}.json"


def _max_age(platform: str) -> float:
    return float(MAX_AGE.get(platform, DEFAULT_MAX_AGE))


def _read(platform: str) -> Optional[dict]:
    """The stored identity as written by :func:`_write`, or None (missing / unreadable / foreign)."""
    try:
        data = json.loads(_path(platform).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("platform") != platform:
        return None
    if not isinstance(data.get("cookies"), list):
        return None
    try:
        data["created"] = float(data.get("created") or 0)
    except (TypeError, ValueError):
        return None
    return data


def _valid_cookie(c: Any, allowed: frozenset[str]) -> bool:
    if not isinstance(c, dict):
        return False
    name, value = c.get("name"), c.get("value")
    if not isinstance(name, str) or name not in allowed:
        return False
    if not isinstance(value, str) or not value or len(value) > MAX_VALUE_LEN:
        return False
    exp = c.get("expires")
    return exp is None or isinstance(exp, (int, float))


def _write(platform: str, data: dict) -> bool:
    path = _path(platform)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                return True
            except PermissionError:            # another worker is reading / replacing it right now
                time.sleep(0.05 * (attempt + 1))
        return False
    except OSError:
        return False
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


# ---------------------------------------------------------------- load / apply
def load(platform: str, now: Optional[float] = None) -> list[dict]:
    """The stored visitor cookies of ``platform`` that are still usable (allow-listed, not expired,
    identity younger than its max age), as dicts ``{name, value, domain, path, expires, secure}``."""
    if not enabled() or not supported(platform):
        return []
    data = _read(platform)
    if data is None:
        return []
    now = time.time() if now is None else now
    if data["created"] <= 0 or now - data["created"] > _max_age(platform):
        return []
    allowed = VISITOR_COOKIES[platform]
    out = []
    for c in data["cookies"]:
        if not _valid_cookie(c, allowed):
            continue
        exp = c.get("expires")
        if exp is not None and exp <= now:
            continue
        out.append(c)
    return out[:MAX_COOKIES]


def primary_value(platform: str, cookies: Iterable[Any]) -> Optional[str]:
    """The value of the platform's primary cookie in ``cookies`` (dicts or ``http.cookiejar.Cookie``)."""
    name = PRIMARY.get(platform)
    if not name:
        return None
    for c in cookies:
        n = c.get("name") if isinstance(c, dict) else getattr(c, "name", None)
        if n == name:
            v = c.get("value") if isinstance(c, dict) else getattr(c, "value", None)
            if v:
                return str(v)
    return None


def apply(session: Any, platform: str) -> int:
    """Put the stored visitor cookies into a ``requests.Session``; returns how many were set."""
    n = 0
    for c in load(platform):
        kwargs = {"domain": c.get("domain") or DEFAULT_DOMAIN[platform], "path": c.get("path") or "/",
                  "secure": bool(c.get("secure"))}
        if c.get("expires") is not None:
            kwargs["expires"] = int(c["expires"])
        try:
            session.cookies.set(c["name"], c["value"], **kwargs)
            n += 1
        except Exception:                      # a malformed entry must never break the task
            continue
    return n


def to_cookiejar(platform: str) -> http.cookiejar.CookieJar:
    """The stored visitor cookies as a plain ``CookieJar`` (for tools with their own session)."""
    jar = http.cookiejar.CookieJar()
    for c in load(platform):
        domain = c.get("domain") or DEFAULT_DOMAIN[platform]
        jar.set_cookie(http.cookiejar.Cookie(
            0, c["name"], c["value"], None, False, domain, bool(domain), domain.startswith("."),
            c.get("path") or "/", True, bool(c.get("secure")),
            int(c["expires"]) if c.get("expires") is not None else None,
            c.get("expires") is None, None, None, {}))
    return jar


# ---------------------------------------------------------------- save / forget
def _snapshot(platform: str, cookies: Iterable[Any]) -> list[dict]:
    allowed = VISITOR_COOKIES[platform]
    seen: dict[tuple[str, str, str], dict] = {}
    for ck in cookies:
        name = getattr(ck, "name", None)
        value = getattr(ck, "value", None)
        if name not in allowed or not isinstance(value, str) or not value or len(value) > MAX_VALUE_LEN:
            continue
        domain = getattr(ck, "domain", "") or DEFAULT_DOMAIN[platform]
        path = getattr(ck, "path", "/") or "/"
        exp = getattr(ck, "expires", None)
        seen[(name, domain, path)] = {
            "name": name, "value": value, "domain": domain, "path": path,
            "expires": float(exp) if isinstance(exp, (int, float)) else None,
            "secure": bool(getattr(ck, "secure", False)),
        }
    return list(seen.values())[:MAX_COOKIES]


def _ckey(platform: str, c: dict) -> tuple[str, str, str]:
    return (c["name"], c.get("domain") or DEFAULT_DOMAIN[platform], c.get("path") or "/")


def _save(platform: str, prim: Optional[str], full: list[dict], changed: Optional[list[dict]] = None,
          now: Optional[float] = None) -> int:
    """Store the visitor identity whose primary cookie is ``prim``.  The stored identity is the same visitor:
    ``changed`` (default: ``full``) is merged into it and its age is kept.  Another or no stored identity:
    ``full`` replaces it (identities are never mixed).  Returns how many cookies the file now holds."""
    now = time.time() if now is None else now
    with _lock:
        if prim is not None and prim in _rejected.get(platform, set()):
            return 0
    old = _read(platform)
    old_prim = primary_value(platform, old["cookies"]) if old is not None else None
    if prim is None and old is not None:
        return 0                     # nothing that identifies a visitor: keep what is stored
    merged: dict[tuple[str, str, str], dict] = {}
    created = now
    if old is not None and prim == old_prim:
        if 0 < old["created"] and now - old["created"] <= _max_age(platform):
            created = old["created"]
        allowed = VISITOR_COOKIES[platform]
        for c in old["cookies"]:
            if _valid_cookie(c, allowed) and (c.get("expires") is None or c["expires"] > now):
                merged[_ckey(platform, c)] = c
        add = full if changed is None else changed
    else:
        add = full
    for c in add:
        merged[_ckey(platform, c)] = c
    data = {"version": FORMAT_VERSION, "platform": platform, "created": created, "updated": now,
            "cookies": list(merged.values())[:MAX_COOKIES]}
    return len(data["cookies"]) if _write(platform, data) else 0


def remember_cookies(platform: str, cookies: Iterable[Any], now: Optional[float] = None) -> int:
    """Save the allow-listed cookies among ``cookies`` (``http.cookiejar.Cookie`` objects) as the
    platform's visitor identity.  Same primary value as the stored identity: merged, age kept; a new
    primary value: replaces it (identities are never mixed).  Returns how many cookies were saved."""
    if not enabled() or not supported(platform):
        return 0
    items = _snapshot(platform, cookies)
    if not items:
        return 0
    return _save(platform, primary_value(platform, items), items, now=now)


def remember(session: Any, platform: str) -> int:
    """:func:`remember_cookies` for a ``requests.Session`` (or anything with a ``cookies`` jar)."""
    jar = getattr(session, "cookies", session)
    try:
        cookies = list(jar)
    except TypeError:
        return 0
    return remember_cookies(platform, cookies)


def forget(platform: str, session: Any = None) -> None:
    """Drop the stored identity (the platform rejected it).  Its primary value -- and the one in
    ``session``, if given -- is not saved again by this process; a fresh identity acquired later is."""
    if not supported(platform):
        return
    rejected = set()
    old = _read(platform)
    if old is not None:
        v = primary_value(platform, old["cookies"])
        if v:
            rejected.add(v)
    if session is not None:
        try:
            v = primary_value(platform, list(getattr(session, "cookies", session)))
        except TypeError:
            v = None
        if v:
            rejected.add(v)
    with _lock:
        _rejected.setdefault(platform, set()).update(rejected)
    try:
        _path(platform).unlink(missing_ok=True)
    except OSError:
        pass


# ---------------------------------------------------------------- exit flush
def track(session: Any, platform: str) -> None:
    """Remember ``session``'s cookie jar so :func:`flush` saves its visitor cookies at exit.  What the jar
    holds right now is its baseline: only cookies the session changes afterwards are saved, so a session
    that merely loaded the identity never overwrites newer values another session received."""
    global _atexit_registered
    if not enabled() or not supported(platform):
        return
    jar = getattr(session, "cookies", None)
    if jar is None:
        return
    try:
        baseline = {_ckey(platform, c): c["value"] for c in _snapshot(platform, list(jar))}
    except TypeError:
        return
    with _lock:
        if any(j is jar for _, j, _b in _tracked):
            return
        _tracked.append((platform, jar, baseline))
        del _tracked[:-MAX_TRACKED]
        if not _atexit_registered:
            atexit.register(flush)
            _atexit_registered = True


def flush() -> int:
    """Save what every tracked jar changed since it was tracked (in tracking order); returns cookies saved."""
    with _lock:
        items = list(_tracked)
        _tracked.clear()
    saved = 0
    for platform, jar, baseline in items:
        try:
            snap = _snapshot(platform, list(jar))
            changed = [c for c in snap if baseline.get(_ckey(platform, c)) != c["value"]]
            if changed:
                saved += _save(platform, primary_value(platform, snap), snap, changed)
        except Exception:                      # never fail an exiting worker over a visitor cookie
            continue
    return saved


def _reset_for_tests() -> None:
    """Forget tracked jars and rejected identities (process state only; files are untouched)."""
    with _lock:
        _tracked.clear()
        _rejected.clear()
