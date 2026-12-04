"""Which notices pop a tray balloon (v0.12).  Pure logic: no Qt, an injectable clock.

A notice can name the problem it is about with a *key* (``MainWindow.notify(key=...)``): ``login:<platform>``,
``expiry:<platform>``, ``verify:<platform>``, ``local:disk`` ...  For one key a balloon pops

* at once the first time, and when its ``sig`` changed (a new hold, a login that went from 「即将过期」 to 「已过期」);
* otherwise at most once per local day (an unsolved old problem is reminded daily, not on every batch).

The state is kept in ``%APPDATA%\\COZONE\\notify_state.json`` so nothing repeats after a restart.  Problems of
one subscription (same subscription + same failure kind) keep their reminder state in subscriptions.json instead
(``Subscription.alert_kind`` / ``alert_at``, see :func:`problem_due`), so it moves and goes with the subscription.

Keys starting with :data:`IMPORTANT_KEY_PREFIXES` are important notices: routine notices never push them out of
the notice history (gui/notice_bar.py).
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Callable, Optional

from .settings import app_dir, atomic_write_text

_log = logging.getLogger("cozone.notify")

# notices that routine ones never push out of the history: 本机问题 (G3), 需要人工验证, 内核有新版本; v0.16: a platform
# paused automatically, with 「继续本平台」 (gui.mw_safety ``platform:<p>``; a cooldown's ``cool:<p>`` ends by itself
# and stays routine), and the bulk queue's batches that wait for the user: held at start-up, with 「继续批量下载」, and
# a platform the breaker held (gui.mw_bulk ``bulk:held`` / ``bulk:breaker:<p>``); v0.17: the summary of a run of
# downloads (gui.mw_tray ``run:summary``)
IMPORTANT_KEY_PREFIXES = ("local:", "verify:", "update:", "platform:", "bulk:held", "bulk:breaker:", "run:")
STATE_FILE = "notify_state.json"
KEEP_DAYS = 14                    # entries not touched for this long are dropped on save
MAX_KEYS = 500                    # never let a junk caller grow the file without bound
# v0.17 (contract C9): the notice history on disk, ``%APPDATA%\COZONE\notices.json`` (written by the notice bar;
# never in a diagnostics bundle: its texts name authors).  The file is
#   {"v": 1, "seen": <time the history was last looked at>, "entries": [{"t": <time>, "title": str, "text": str,
#    "level": str, "key": str, "count": int}, ...]}
# with at most ``notice_bar.HISTORY`` entries, none older than NOTICES_KEEP_DAYS, written at most once per
# NOTICES_WRITE_GAP_S seconds; a damaged file is set aside (``durable.set_aside``) and ignored.  v0.16 ignores the file
# (``count`` is 1 for an entry whose text carries its own count, pushed with ``counted=False``: there is no counted
# key, and a restored entry reads 「×N」 for a count over 1)
NOTICES_FILE = "notices.json"
NOTICES_VERSION = 1
NOTICES_KEEP_DAYS = 14
NOTICES_WRITE_GAP_S = 2.0
NOTICE_ENTRY_KEYS = ("t", "title", "text", "level", "key", "count")


def notices_file() -> Path:
    """Where the notice history is kept (``NOTICES_FILE`` in the app dir)."""
    return app_dir() / NOTICES_FILE


def notices_doc(entries, seen: float, now: float, cap: int) -> dict:
    """The content of notices.json for the history ``entries`` (dicts with ``NOTICE_ENTRY_KEYS``, oldest first):
    those of the last NOTICES_KEEP_DAYS days with a text, at most ``cap`` (the newest)."""
    out = []
    for e in entries or ():
        try:
            t = float(e["t"])
            text = str(e.get("text") or "").strip()
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        if not text or not 0 <= now - t + 5.0 <= NOTICES_KEEP_DAYS * 86400.0 + 5.0:
            continue
        out.append({"t": t, "title": str(e.get("title") or ""), "text": text, "level": str(e.get("level") or "info"),
                    "key": str(e.get("key") or ""), "count": max(1, int(_num(e.get("count"), 1.0)))})
    out = out[-max(0, int(cap)):] if cap > 0 else []
    return {"v": NOTICES_VERSION, "seen": max(0.0, _num(seen)), "entries": out}


def parse_notices(doc, now: float) -> tuple[list[dict], float]:
    """``(entries, seen)`` of a notices.json content (junk entries and those older than NOTICES_KEEP_DAYS dropped;
    anything that is not the format: nothing)."""
    if not isinstance(doc, dict) or doc.get("v") != NOTICES_VERSION or not isinstance(doc.get("entries"), list):
        return [], 0.0
    clean = notices_doc(doc["entries"], _num(doc.get("seen")), now, len(doc["entries"]))
    return clean["entries"], clean["seen"]


def important_key(key: str) -> bool:
    """Whether a notice key marks an important notice (``IMPORTANT_KEY_PREFIXES``)."""
    return str(key or "").startswith(IMPORTANT_KEY_PREFIXES)


def day_of(ts: float) -> str:
    """The local calendar day of a Unix time, ``YYYY-MM-DD`` ('' for junk)."""
    try:
        return time.strftime("%Y-%m-%d", time.localtime(float(ts)))
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


def problem_due(prev_kind: str, prev_at: float, kind: str, now: float) -> bool:
    """A subscription's problem ``kind`` (a failure group) is worth a balloon now: it is new or changed (not the
    kind reminded last), or the same unsolved problem was last reminded on an earlier day."""
    if not kind:
        return False
    if kind != (prev_kind or "") or not prev_at:
        return True
    return day_of(prev_at) != day_of(now)


def state_path() -> Path:
    return app_dir() / STATE_FILE


class NotifyPolicy:
    """Per-key balloon decisions with a persisted state ``{key: {"day", "at", "sig", "n"}}``."""

    def __init__(self, path: Optional[Path] = None, clock: Callable[[], float] = time.time):
        self._path = path
        self.clock = clock
        self.state: dict[str, dict] = {}

    # ------------------------------------------------------------------ io
    @property
    def path(self) -> Path:
        return self._path or state_path()

    @classmethod
    def load(cls, path: Optional[Path] = None, clock: Callable[[], float] = time.time) -> "NotifyPolicy":
        pol = cls(path, clock)
        try:
            f = pol.path
            data = json.loads(f.read_text("utf-8")) if f.exists() else {}
        except (OSError, ValueError) as e:
            _log.warning("notify_state.json 无法读取（%s），通知提醒从头开始", type(e).__name__)
            data = {}
        if isinstance(data, dict):
            for k, v in data.items():
                if isinstance(k, str) and isinstance(v, dict):
                    pol.state[k] = {"day": str(v.get("day") or ""), "at": _num(v.get("at")),
                                    "sig": str(v.get("sig") or ""), "n": int(_num(v.get("n")))}
        return pol

    def save(self) -> None:
        now = self._now()
        old = [k for k, v in self.state.items() if now - _num(v.get("at")) > KEEP_DAYS * 86400]
        for k in old:
            del self.state[k]
        if len(self.state) > MAX_KEYS:
            for k in sorted(self.state, key=lambda k: _num(self.state[k].get("at")))[:len(self.state) - MAX_KEYS]:
                del self.state[k]
        try:
            atomic_write_text(self.path, json.dumps(self.state, ensure_ascii=False, indent=1))
        except OSError:
            pass                              # a reminder state is never worth an error

    # ------------------------------------------------------------------ decisions
    def _now(self, now: Optional[float] = None) -> float:
        if now is not None:
            return float(now)
        try:
            return float(self.clock())
        except Exception:  # noqa: BLE001 - a broken test clock must not break a notice
            return time.time()

    def due(self, key: str, sig: str = "", now: Optional[float] = None) -> bool:
        """Would a balloon for ``key`` pop now?  New key, changed ``sig`` or not reminded today yet."""
        if not key:
            return True
        e = self.state.get(key)
        if e is None or e.get("sig", "") != str(sig or ""):
            return True
        return e.get("day", "") != day_of(self._now(now))

    def mark(self, key: str, sig: str = "", now: Optional[float] = None) -> None:
        """Remember that the balloon of ``key`` popped (saved at once)."""
        if not key:
            return
        t = self._now(now)
        e = self.state.get(key) or {}
        self.state[key] = {"day": day_of(t), "at": t, "sig": str(sig or ""), "n": int(_num(e.get("n")))}
        self.save()

    def should_pop(self, key: str, sig: str = "", now: Optional[float] = None) -> bool:
        """:meth:`due` and, when it is, :meth:`mark` in one go."""
        if not self.due(key, sig, now):
            return False
        self.mark(key, sig, now)
        return True

    def forget(self, key: str) -> None:
        """The problem is solved: its next occurrence pops at once."""
        if self.state.pop(key, None) is not None:
            self.save()

    def bump(self, key: str, now: Optional[float] = None) -> int:
        """Count one more event of ``key`` today and return today's count (1 on a new day)."""
        t = self._now(now)
        day = day_of(t)
        e = self.state.get(key) or {}
        n = int(_num(e.get("n"))) + 1 if e.get("day") == day else 1
        self.state[key] = {"day": day, "at": t, "sig": str(e.get("sig") or ""), "n": n}
        self.save()
        return n


def _num(v, default: float = 0.0) -> float:
    if isinstance(v, bool):
        return default
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    return f if 0 <= f < float("inf") else default         # NaN / negative / inf -> default
