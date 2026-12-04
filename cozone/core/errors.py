"""Structured error kinds shared by engines (producers) and the scheduler (consumer).

Engines raise ``EngineError`` (or a subclass) with a ``kind``; the worker forwards the kind in the
``error`` event (``{"t": "error", "msg": ..., "kind": "rate_limited"}``) and in ``done`` events as
``incomplete: true`` when a listing could not be fully enumerated.  The scheduler decides retry /
cool-down / "platform changed" handling from the kind and only falls back to ``classify_message``
for errors that carry no kind (old workers, third-party exceptions).

v0.11: ``NEED_VERIFY`` (``NeedVerifyError``) = a logged-in run hit a human verification (slider / captcha /
login rejected).  Engines raise it explicitly; it is never inferred from message text.  Everywhere else it
is handled like ``NEED_LOGIN`` (no automatic retry); the ``error`` event carries ``"need_verify": true``.

v0.12: ``LOCAL`` (``LocalError``, ``DiskFullError``, ``NetworkDownError``) = a problem of this machine: the disk is
full, the download drive is missing or the network is down.  The task waits; it is never a platform failure (no
platform cooldown, no automatic extractor update).  ``is_disk_full`` / ``is_network_down`` know it only by errno /
winerror and a few local error texts, never by an HTTP status or page text, a refused / reset connection or a
time-out.  ``classify_message`` checks them first; ``refine_kind`` turns a TRANSIENT / RATE_LIMITED error into LOCAL.
The ``error`` event of a local error carries ``"local": "disk" | "root" | "net"`` (``LOCAL_LABELS``).

v0.12: ``BROWSER_CRASHED`` (the hidden browser's page died) is shared by dy_sign, the engines and the scheduler, which
retries it like a TRANSIENT error but never counts it as a platform change (``is_browser_crash``).

v0.13: ``is_connection_error`` - the connection itself failed (dropped / reset / refused / timed out, a name lookup,
「HTTP 0」 / 「请求超时」 of the hidden browser).  The scheduler retries such a final TRANSIENT failure as before but
never counts it toward 「平台多次失败」 or the automatic extractor update: a Wi-Fi drop or a wake from sleep is no
platform change.

v0.16: ``tell_reason(em, code, section)`` - an engine tells the scheduler *why* its attempt ends with a short code
(``task_state.REASONS``, kept as ``TaskState.error_reason``): a ``{"t": "reason", "code": ..., "section": ...}`` event
of its own, before the error.  ``SoftBlockError``: Instagram redirected the logged-in run to its home page (a soft
block, ``code`` 'soft_block'): a RATE_LIMITED error the scheduler answers with its cooldown ladder instead of a retry.
"""
from __future__ import annotations

import re
from enum import Enum


class ErrorKind(str, Enum):
    PERMANENT = "permanent"        # 不存在 / 已删除 / 私密且无法登录解决 / 链接无法识别 -> 不重试
    TRANSIENT = "transient"        # 网络、超时、5xx、接口偶发 -> 退避重试
    RATE_LIMITED = "rate_limited"  # 429 / 风控 / 频繁 -> 平台冷却 + 更长退避
    NEED_LOGIN = "need_login"      # 需要登录 -> 不自动重试，提示登录
    NEED_VERIFY = "need_verify"    # 已登录但平台要求人工验证（滑块 / 验证码 / 登录被拒）-> 同 NEED_LOGIN，不自动重试
    UNSUPPORTED = "unsupported"    # 功能在当前构建/平台不支持（如精简版抖音主页）-> 不重试、不算改版
    INCOMPLETE = "incomplete"      # 列表没有完整枚举（限流中断等）；任务可“完成”但增量停止不得推进
    LOCAL = "local"                # 本机问题：磁盘满 / 下载盘不在 / 断网 -> 任务等待，永远不算平台失败


class EngineError(RuntimeError):
    """Base class for errors engines raise on purpose."""

    kind: ErrorKind = ErrorKind.TRANSIENT

    def __init__(self, message: str, kind: ErrorKind | None = None):
        super().__init__(message)
        if kind is not None:
            self.kind = kind


class PermanentError(EngineError):
    kind = ErrorKind.PERMANENT


# v0.14 contract stubs (the YouTube / BT engines before their groups land): a PERMANENT error with this text
IN_DEVELOPMENT = "这个功能还在开发"


class TransientError(EngineError):
    kind = ErrorKind.TRANSIENT


class RateLimitedError(EngineError):
    kind = ErrorKind.RATE_LIMITED


class SoftBlockError(RateLimitedError):
    """v0.16: Instagram sent the logged-in run back to its home page before anything was saved (a soft block).  The
    scheduler learns it from the ``reason`` event (``tell_reason``): no retry, its own cooldown ladder."""


class NeedLoginError(EngineError):
    kind = ErrorKind.NEED_LOGIN


NEED_VERIFY_MSG = "平台要求人工验证（滑块、验证码或登录被拒），请在浏览器里完成验证后再重试"


class NeedVerifyError(EngineError):
    """A logged-in run hit a human verification.  Not a NeedLoginError: ``except NeedLogin`` must not catch it."""

    kind = ErrorKind.NEED_VERIFY

    def __init__(self, message: str = "", kind: ErrorKind | None = None):
        super().__init__(message or NEED_VERIFY_MSG, kind)


class UnsupportedError(EngineError):
    kind = ErrorKind.UNSUPPORTED


class IncompleteError(EngineError):
    kind = ErrorKind.INCOMPLETE


# ---------------------------------------------------------------- this machine's problems (v0.12)
# ``LocalError.local`` -> what the user is told
LOCAL_LABELS = {"disk": "磁盘空间不足", "root": "下载目录不可用", "net": "网络不可用"}


class LocalError(EngineError):
    """A problem of this machine, not of the platform: ``local`` is ``disk`` / ``root`` / ``net``.  Without
    ``local`` a subclass gives its own, a plain ``LocalError`` reads it from the message ('' when it says nothing)."""

    kind = ErrorKind.LOCAL
    local = ""

    def __init__(self, message: str = "", local: str | None = None, kind: ErrorKind | None = None):
        what = str(local) if local is not None else (type(self).local or local_kind(message))
        super().__init__(message or LOCAL_LABELS.get(what, "本机问题"), kind)
        self.local = what


class DiskFullError(LocalError):
    local = "disk"


class NetworkDownError(LocalError):
    local = "net"


# Only errno / winerror and local error texts: never an HTTP status or page text, never a refused / reset
# connection (WinError 10061 / 10054) or a time-out (10060).
_DISK_FULL_RE = re.compile(r"\[(?:Errno 28|WinError (?:112|39))\]|No space left on device|"
                           r"There is not enough space on the disk|database or disk is full|磁盘空间不足", re.I)
_DISK_FULL_ERRNO = (28,)              # ENOSPC
_DISK_FULL_WINERROR = (112, 39)       # ERROR_DISK_FULL, ERROR_HANDLE_DISK_FULL
_NET_DOWN_RE = re.compile(r"getaddrinfo failed|NameResolutionError|Failed to resolve|"
                          r"Temporary failure in name resolution|\[(?:WinError|Errno) (?:10051|10065)\]|"
                          r"Unable to connect to proxy|ProxyError", re.I)
_NET_DOWN_CODES = (10051, 10065)      # WSAENETUNREACH, WSAEHOSTUNREACH (errno and winerror alike)


def _chain(exc: BaseException, limit: int = 16):
    """``exc`` and what it wraps: ``__cause__``, ``__context__``, a ``reason`` (urllib3) and exception ``args``."""
    seen: set[int] = set()
    todo: list = [exc]
    while todo and len(seen) < limit:
        e = todo.pop(0)
        if not isinstance(e, BaseException) or id(e) in seen:
            continue
        seen.add(id(e))
        yield e
        todo += [e.__cause__, e.__context__, getattr(e, "reason", None)]
        todo += [a for a in getattr(e, "args", ()) if isinstance(a, BaseException)]


def _text(e: BaseException) -> str:
    try:
        return f"{type(e).__name__}: {e}"
    except Exception:  # noqa: BLE001 - a broken __str__
        return type(e).__name__


def _local_match(x, pattern: re.Pattern[str], errnos: tuple, winerrors: tuple) -> bool:
    if x is None:
        return False
    if not isinstance(x, BaseException):
        return bool(pattern.search(str(x)))
    for e in _chain(x):
        if getattr(e, "errno", None) in errnos or getattr(e, "winerror", None) in winerrors:
            return True
        if pattern.search(_text(e)):
            return True
    return False


def is_disk_full(x) -> bool:
    """``x`` (an exception or a text) says the disk is full: errno 28, winerror 112 / 39, or a known text (also in
    ``__cause__`` / ``__context__`` / ``args``)."""
    return _local_match(x, _DISK_FULL_RE, _DISK_FULL_ERRNO, _DISK_FULL_WINERROR)


def is_network_down(x) -> bool:
    """``x`` (an exception or a text) says the network is down: a failed name lookup, an unreachable network /
    host (WinError 10051 / 10065) or the user's proxy cannot be reached."""
    return _local_match(x, _NET_DOWN_RE, _NET_DOWN_CODES, _NET_DOWN_CODES)


def local_kind(x) -> str:
    """``disk`` / ``net`` when ``x`` (an exception or a text) is this machine's problem, else ''."""
    if is_disk_full(x):
        return "disk"
    if is_network_down(x):
        return "net"
    return ""


def refine_kind(kind, text) -> ErrorKind:
    """``kind`` (an ``ErrorKind`` or its value), made LOCAL when it is TRANSIENT / RATE_LIMITED and ``text`` (an
    exception or a text) is a full disk or a network that is down.  Other kinds stay; no kind ->
    ``classify_message``."""
    try:
        k = ErrorKind(getattr(kind, "value", kind)) if kind else None
    except ValueError:
        k = None
    if k is None:
        return classify_message(text if isinstance(text, str) else (_text(text) if text is not None else ""))
    if k in (ErrorKind.TRANSIENT, ErrorKind.RATE_LIMITED) and local_kind(text):
        return ErrorKind.LOCAL
    return k


# ---------------------------------------------------------------- the hidden browser crashed (v0.12)
# The hidden page's render process died (out of memory, killed): dy_sign / the 抖音 and 小红书 engines raise
# ``TransientError(BROWSER_CRASHED)`` when nothing was saved yet.  Retried like any TRANSIENT error, but an extractor
# update cannot help it: never 「平台多次失败」.
BROWSER_CRASHED = "内置浏览器意外退出（可能内存不足），已下载的保留，下次运行补齐"


def is_browser_crash(x) -> bool:
    """``x`` (an exception or a text) is the hidden browser's crash (``BROWSER_CRASHED``)."""
    try:
        return BROWSER_CRASHED in str(x or "")
    except Exception:  # noqa: BLE001 - a broken __str__
        return False


# ---------------------------------------------------------------- the connection failed (v0.13)
# The way to the platform broke, not the platform: requests / urllib3 / socket texts, the Windows socket codes
# (10053 aborted, 10054 reset, 10060 timed out, 10061 refused) and the hidden browser's own words for a request that
# got no answer.  Never an HTTP status other than 0, never a page text.
_CONN_RE = re.compile(r"Connection (?:aborted|reset|refused|broken)|Connection(?:Aborted|Reset|Refused)?Error|"
                      r"RemoteDisconnected|Remote end closed connection|timed out|(?:Read|Connect)Timeout|"
                      r"TimeoutError|EOF occurred in violation of protocol|UNEXPECTED_EOF_WHILE_READING|"
                      r"\[(?:WinError|Errno) (?:10053|10054|10060|10061)\]|HTTP 0(?![\d.xX])|请求超时", re.I)
_CONN_CODES = (10053, 10054, 10060, 10061)


def is_connection_error(x) -> bool:
    """``x`` (an exception or a text) says the connection itself failed: dropped, reset, refused or timed out, a
    failed name lookup / an unreachable network or proxy (``is_network_down``), or a request of the hidden browser
    that got no answer (「HTTP 0」 / 「请求超时」).  Also in ``__cause__`` / ``__context__`` / ``args``; never
    raises."""
    try:
        if x is None:
            return False
        if is_network_down(x):
            return True
        if isinstance(x, BaseException) and any(isinstance(e, (ConnectionError, TimeoutError)) for e in _chain(x)):
            return True
        return _local_match(x, _CONN_RE, _CONN_CODES, _CONN_CODES)
    except Exception:  # noqa: BLE001 - a broken __str__
        return False


# Keyword fallback for errors that carry no kind.  Order matters: the first match wins (LOCAL comes first).
_RULES: tuple[tuple[ErrorKind, re.Pattern[str]], ...] = (
    (ErrorKind.NEED_LOGIN, re.compile(r"需要登录|login required|log in|未登录|请登录|checkpoint_required", re.I)),
    (ErrorKind.RATE_LIMITED, re.compile(
        r"(?<![\w/])429(?![\w/])|too many requests|rate.?limit|限流|频繁|风控|请稍后再试|请求过于", re.I)),
    (ErrorKind.UNSUPPORTED, re.compile(r"精简版|不支持|(?i:unsupported)|\bLITE\b")),
    (ErrorKind.PERMANENT, re.compile(
        r"不存在|找不到|无法识别|已删除|没有可下载|没有找到|无法从链接|not found|does not exist|"
        r"404|410|private account|has been deleted|unavailable|无法访问该用户|账号不存在", re.I)),
)


def classify_message(msg: str) -> ErrorKind:
    """Best-effort classification of a free-text error message (fallback only).  v0.12: a full disk / a network that
    is down (``local_kind``) wins over every other rule."""
    text = msg or ""
    if local_kind(text):
        return ErrorKind.LOCAL
    for kind, pat in _RULES:
        if pat.search(text):
            return kind
    return ErrorKind.TRANSIENT


def kind_from_event(ev: dict) -> ErrorKind:
    """Kind of an ``error`` event: explicit ``kind`` field first, then the ``need_verify`` flag (v0.12: then the
    ``local`` field), keyword fallback last (which never yields NEED_VERIFY)."""
    k = ev.get("kind")
    if k:
        try:
            return ErrorKind(k)
        except ValueError:
            pass
    if ev.get("need_verify"):
        return ErrorKind.NEED_VERIFY
    if ev.get("local"):
        return ErrorKind.LOCAL
    return classify_message(str(ev.get("msg", "")))


# ---------------------------------------------------------------- why an attempt ends (v0.16)
# the event that carries the code (``task_state.REASONS``) from the worker to the scheduler
REASON_EVENT = "reason"


def section_where(section: str) -> str:
    """「读取 Reels 时」 / 「读取帖子时」: where in a listing a soft block stopped it (「主页」 when unknown)."""
    section = str(section or "").strip() or "主页"
    return f"读取 {section} 时" if section.isascii() else f"读取{section}时"


def tell_reason(em, code: str, section: str = "") -> bool:
    """Send the ``reason`` event: ``code`` (a ``task_state.REASONS`` code), ``section`` (the part of a listing it is
    about, e.g. 「Reels」; '' for none).  It goes through the emitter's ``reason`` method when it has one, else its
    own writer; an emitter with neither (a test double) gets nothing.  True when it was sent; never raises."""
    if not code:
        return False
    reason = getattr(em, "reason", None)
    try:
        if callable(reason):
            reason(str(code), str(section or ""))
            return True
    except Exception:  # noqa: BLE001 - telling why must never break the task
        return False
    send = getattr(em, "_send", None)
    if not callable(send):
        return False
    ev = {"t": REASON_EVENT, "code": str(code)}
    if section:
        ev["section"] = str(section)
    try:
        send(ev)
    except Exception:  # noqa: BLE001 - telling why must never break the task
        return False
    return True
