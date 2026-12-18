"""Per-platform 「需要人工验证」 holds (v0.11), kept in ``<app_dir>/login_guard.json``.

A hold says: a logged-in run of this platform hit a human verification (slider / captcha / login rejected,
``ErrorKind.NEED_VERIFY``).  The scheduler sets it and keeps the platform's logged-in tasks from starting
until the user has solved the verification and released it; the automatic subscription update skips them.
This module only stores the holds; it decides nothing.

File format: ``{"<platform>": {"since": unix time, "reason": str, "url": str}, ...}``. A missing file with no
unfinished recovery means nothing is held. Every call is thread-safe; writes are atomic (temp file + fsync + replace,
the previous
version kept as login_guard.json.bak) and the file is re-read whenever it changed on disk, so other processes see the
same holds.  A write that fails is logged and the new state stays in effect for this process.

v0.17 (``core.durable``): a DAMAGED file (it does not parse) is set aside and read on the safe side - Instagram, every
platform of login_guard.json.bak and every platform key still recognisable in the damaged file are held, and a new
file with those recoverable holds is written at once (``damage_report`` tells the window). Completely erased keys
absent from the backup cannot be inferred. A file
another program holds (it cannot be opened) preserves the last state: nothing is set aside, written or released;
it is read again a few seconds later. On a first unreadable load the backup's real holds and a temporary
Instagram precaution apply; the precaution is never persisted. A damaged original that cannot be preserved is also
never replaced. If recovery is interrupted before its first save, the latest .bad copy retains conservative holds.

``carries_login(spec)`` / ``blocks(platform, spec)``: only tasks that send login cookies (a cookies file or a
browser source in ``TaskSpec.cookies``) are held; anonymous tasks of a held platform run as usual.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Optional

from . import durable as _durable
from . import settings as _settings
from .legacy_names import profile_directory as _profile_directory
from .models import PLATFORM_LABELS, Platform

_log = logging.getLogger("cozone.login_guard")

FILE_NAME = "login_guard.json"
MAX_REASON = 500
MAX_URL = 2000

_lock = threading.RLock()
_state: Optional[dict] = None       # last known holds of this process
_sig: Optional[tuple] = None        # (path, mtime_ns, size) of the file ``_state`` belongs to
# v0.17: a damaged file is read on the safe side - these platforms are held whatever it said
SAFE_SIDE = ("instagram",)
DAMAGED_REASON = "验证状态文件损坏，按需要人工验证处理"
RECOVERED_REASON = "损坏的原验证文件仍记录此平台需要验证，请在登录管理完成处理"
LOCKED_REASON = "验证状态文件被占用，读取完成前暂停带登录的任务"
LOCKED_RETRY_S = 5.0                # a file another program holds is read again after this many seconds
KEEP_BAK = 0                        # every write keeps the version it replaces as login_guard.json.bak
_locked_at: Optional[float] = None  # monotonic time of the last read that found the file held (None: it was not)
_damage: Optional[dict] = None      # what the last read of a damaged file did (``damage_report``)
_pending: Optional[dict] = None     # holds of this process that could not be written (merged in once it can be read)
_locked_bak: dict = {}
_precautionary: set[str] = set()    # temporary guards while the original is unreadable; never written as real holds


_ORIG_APP_DIR = _settings.app_dir
_ENSURED_DIRS: set[str] = set()


def _guard_file_path(*, create_dir: bool) -> Path:
    if _settings.app_dir is _ORIG_APP_DIR:
        d = _profile_directory()
        if create_dir:
            key = str(d)
            if key not in _ENSURED_DIRS:
                if not d.is_dir():
                    d.mkdir(parents=True, exist_ok=True)
                if len(_ENSURED_DIRS) > 128:
                    _ENSURED_DIRS.clear()
                _ENSURED_DIRS.add(key)
        return d / FILE_NAME
    return _settings.app_dir() / FILE_NAME


def guard_file() -> Path:
    return _guard_file_path(create_dir=True)


_ORIG_GUARD_FILE = guard_file


def invalidate_cache() -> None:
    """Clear the in-memory login_guard stat/state and ensured-dir caches."""
    global _state, _sig, _locked_at, _damage, _pending, _locked_bak, _precautionary
    with _lock:
        _state = None
        _sig = None
        _locked_at = None
        _damage = None
        _pending = None
        _locked_bak = {}
        _precautionary = set()
        _ENSURED_DIRS.clear()


def _key(platform) -> str:
    return str(getattr(platform, "value", platform) or "").strip()


def _label(k: str) -> str:
    try:
        return PLATFORM_LABELS[Platform(k)]
    except (ValueError, KeyError):
        return k


def _entry(d) -> Optional[dict]:
    """A clean hold entry from whatever the file holds (None for junk)."""
    if not isinstance(d, dict):
        return None
    try:
        since = float(d.get("since") or 0.0)
    except (TypeError, ValueError):
        since = 0.0
    if since != since:                  # NaN
        since = 0.0
    return {"since": since, "reason": str(d.get("reason") or "")[:MAX_REASON], "url": str(d.get("url") or "")[:MAX_URL]}


def _stat_sig(p: Path) -> tuple:
    try:
        st = os.stat(p)
        return (str(p), st.st_mtime_ns, st.st_size)
    except OSError:
        return (str(p), None, None)


def _clean(data) -> dict:
    out = {}
    if not isinstance(data, dict):
        return out
    for k, v in data.items():
        e = _entry(v)
        if e is not None and _key(k):
            out[_key(k)] = e
    return out


def _known_keys() -> list:
    return [p.value for p in Platform if p.value != "unknown"]


def _recognised(aside: Optional[Path]) -> list:
    """Platform keys still written (as a JSON key) in the damaged file set aside at ``aside``."""
    if aside is None:
        return []
    try:
        raw = aside.read_bytes()[:1_000_000].decode("utf-8", "ignore")
    except OSError:
        return []
    return [k for k in _known_keys() if f'"{k}"' in raw]


def _read(p: Path) -> Optional[dict]:
    """The holds in ``p``; None when it cannot be opened now (another program holds it: keep the last state)."""
    global _damage, _locked_bak
    first = _state is None
    res = _durable.read_json(p, expect=dict, retries=_durable.GUI_RETRIES if first else 0,
                             max_wait=_durable.GUI_MAX_WAIT if first else 0.0)
    if res.source == "main":
        return _clean(res.data)
    if res.source == "missing":
        # Recovery may have moved the original and then failed to write its replacement. Do not interpret the
        # next start as an empty guard file; salvage the most recent preserved damage without modifying it.
        archived = list(p.parent.glob(p.name + ".bad*"))
        if not archived:
            return {}
        latest = max(archived, key=lambda f: _stat_sig(f)[1] or 0)
        res = _durable.ReadResult(None, "none", latest, error="上次损坏恢复未完成")
    if res.source == "locked":
        _locked_bak = _clean(res.data)
        return None
    out = _clean(res.data)                       # (the backup's holds, if any)
    if res.source == "bak" and res.set_aside is None and not res.error:
        _log.warning("%s 不存在，已用备份里的 %d 个验证保持", FILE_NAME, len(out))
        _write(p, out)                           # (a missing file with a backup: not damaged)
        return out
    added = []
    now = time.time()
    for k in _recognised(res.set_aside or p):
        if k not in out:
            out[k] = {"since": now, "reason": RECOVERED_REASON, "url": ""}
    for k in SAFE_SIDE:
        if k not in out:
            out[k] = {"since": now, "reason": DAMAGED_REASON, "url": ""}
            added.append(k)
    _damage = {"aside": res.set_aside.name if res.set_aside is not None else "", "platforms": sorted(out),
               "added": added, "at": now, "error": res.error}
    _log.warning("%s 已损坏（%s）：按需要人工验证处理，暂停带登录的任务：%s", FILE_NAME, res.error,
                 "、".join(_label(k) for k in sorted(out)))
    if res.set_aside is None and p.exists():
        # The backup may be valid while the original's rename is denied. Keep the salvageable original intact,
        # retry reading later, and merge real new holds only once preservation succeeds.
        _locked_bak = out
        return None
    _write(p, out)
    return out


def _load() -> dict:
    """The current holds (caller holds ``_lock``); re-read only when the file changed (a held file: every
    ``LOCKED_RETRY_S``)."""
    global _state, _sig, _locked_at, _damage, _pending, _locked_bak, _precautionary
    p = _guard_file_path(create_dir=False) if guard_file is _ORIG_GUARD_FILE else guard_file()
    sig = _stat_sig(p)
    if _state is not None and sig == _sig and (
            _locked_at is None or 0 <= time.monotonic() - _locked_at < LOCKED_RETRY_S):
        return _state
    if _state is None or _sig is None or _sig[0] != str(p):
        _state = _damage = _pending = _locked_at = None     # (a first read, or another app dir: start afresh)
        _locked_bak, _precautionary = {}, set()
    # A failed stat can mean PermissionError as well as FileNotFoundError. read_json distinguishes the two.
    data = _read(p)
    if data is None:                             # held by another program: change nothing
        if _locked_at is None:
            _log.warning("%s 被其他程序占用：保持上一次的验证状态，不改动它", FILE_NAME)
        _locked_at = time.monotonic()
        current = dict(_locked_bak)
        current.update(_state or {})
        for key in SAFE_SIDE:
            if key not in current:
                current[key] = {"since": time.time(), "reason": LOCKED_REASON, "url": ""}
                _precautionary.add(key)
        _state = current
        _sig = sig
        return _state
    _locked_at = None
    _locked_bak, _precautionary = {}, set()
    if _pending is not None:
        _merge_pending(p, data)
    _state = data
    _sig = _stat_sig(p)
    return _state


def _merge_pending(p: Path, data: dict) -> None:
    """The file can be read again after holds of this process could not be written: they join what it says (a hold
    is never lost; a release that could not be written may come back - the safe side)."""
    global _pending
    extra = {k: v for k, v in (_pending or {}).items() if k not in data}
    _pending = None
    if extra:
        data.update(extra)
        _log.warning("%s 又能读取了：补上本次没能保存的验证保持：%s", FILE_NAME, "、".join(_label(k) for k in extra))
        if not _write(p, data):
            _pending = dict(data)


def _write(p: Path, data: dict) -> bool:
    """Write the holds (fsync, the previous version kept as .bak); False (logged) when it could not."""
    try:
        _durable.atomic_write_text(p, json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True),
                                   keep_bak=KEEP_BAK)
        return True
    except OSError as e:
        _log.warning("无法保存 %s：%s", FILE_NAME, e)
        return False


def _save(data: dict) -> None:
    """Write ``data`` atomically (caller holds ``_lock``).  On failure the new state still applies here."""
    global _state, _sig, _pending
    p = guard_file()
    if _locked_at is not None:
        # Reading may be denied even when replacing is allowed: never overwrite an unread original.
        _pending = {k: dict(v) for k, v in data.items()
                    if k not in _precautionary or v.get("reason") != LOCKED_REASON}
        _state = dict(data)
        _sig = _stat_sig(p)
        return
    _pending = None if _write(p, data) else dict(data)
    _state, _sig = data, _stat_sig(p)


def damage_report() -> Optional[dict]:
    """v0.17: what the last read of a damaged login_guard.json did - ``{"aside": the name it was set aside under
    ('' = it could not be moved), "platforms": every platform held after it, "added": those held only because of
    the damage, "at": time, "error": why}``; None when no damaged file was read in this process."""
    with _lock:
        _load()
        return dict(_damage) if _damage is not None else None


def is_locked() -> bool:
    """v0.17: the last read found login_guard.json held by another program (nothing of it was changed)."""
    with _lock:
        _load()
        return _locked_at is not None


def held(platform) -> Optional[dict]:
    """``{"since", "reason", "url"}`` while ``platform`` is held, else None."""
    k = _key(platform)
    if not k:
        return None
    with _lock:
        e = _load().get(k)
        return dict(e) if e is not None else None


def hold(platform, reason: str, url: str = "", now: Optional[float] = None) -> bool:
    """Hold ``platform``.  Returns True for a new hold; on an existing one ``since`` is kept and a non-empty
    ``reason`` / ``url`` replace the old ones (False)."""
    k = _key(platform)
    if not k:
        raise ValueError("platform must not be empty")
    with _lock:
        data = dict(_load())
        old = data.get(k)
        if old is None:
            e = _entry({"since": time.time() if now is None else now, "reason": reason, "url": url})
        else:
            e = dict(old)
            if reason:
                e["reason"] = str(reason)[:MAX_REASON]
            if url:
                e["url"] = str(url)[:MAX_URL]
            if e == old:
                return False            # nothing new: no write
        data[k] = e
        _save(data)
    if old is None:
        _log.warning("%s 需要人工验证：已保持，带登录的任务暂不运行", _label(k))
    return old is None


def release(platform) -> bool:
    """Lift the hold of ``platform``.  Returns True when it was held."""
    k = _key(platform)
    if not k:
        return False
    with _lock:
        data = dict(_load())
        if _locked_at is not None:
            _log.warning("%s 被占用，暂不能解除 %s 的验证保持；读取恢复后再试", FILE_NAME, _label(k))
            return False
        if data.pop(k, None) is None:
            return False
        _save(data)
    _log.info("%s 的人工验证保持已解除", _label(k))
    return True


def release_damage(platform, expected: Optional[dict] = None) -> bool:
    """Acknowledge only a damage-added precaution, atomically; an actual account challenge never matches.

    Called only for the damage report's ``added`` keys. Re-check the current reason under the write lock so a
    challenge arriving after the notice was shown cannot be removed by its stale confirmation button.
    """
    k = _key(platform)
    if not k:
        return False
    with _lock:
        data = dict(_load())
        current = data.get(k)
        if (_locked_at is not None or current is None or current.get("reason") != DAMAGED_REASON
                or expected is not None and current != expected):
            return False
        data.pop(k)
        _save(data)
    _log.info("%s 因文件损坏新增的临时保持已确认解除，真实账号验证保持不受影响", _label(k))
    return True


def all_held() -> dict:
    """``{platform: {"since", "reason", "url"}}`` of every held platform."""
    with _lock:
        state = _load()
        if not state:
            return {}
        return {k: dict(v) for k, v in state.items()}


def carries_login(spec_or_cookies) -> bool:
    """Whether a task sends login credentials: ``TaskSpec.cookies`` (or that dict itself) names a cookies file
    or a browser, or the task targets a token-login platform with a stored token and no explicit ``mode='none'``
    opt-out."""
    c = getattr(spec_or_cookies, "cookies", spec_or_cookies)
    if isinstance(c, dict):
        if str(c.get("mode") or "").strip().lower() == "none":
            return False
        if c.get("file") or c.get("browser"):
            return True
    platform = _key(getattr(spec_or_cookies, "platform", ""))
    if platform:
        from . import cookies as _cookies

        if platform in _cookies.TOKEN_LOGIN and _cookies.has_token_login(platform):
            return True
    return False


def blocks(platform, spec_or_cookies) -> bool:
    """A held platform keeps this task from starting (only tasks with login cookies are held)."""
    return carries_login(spec_or_cookies) and held(platform) is not None


__all__ = ["FILE_NAME", "guard_file", "held", "hold", "release", "all_held", "carries_login", "blocks",
           "damage_report", "is_locked", "release_damage", "invalidate_cache"]
