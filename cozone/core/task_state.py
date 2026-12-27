"""Task state and the pure helpers around it (no threads, no processes).

Split out of ``core/scheduler.py`` (which re-exports every name here): the status constants and their
labels, the priority values, the user-visible notes, :class:`TaskState` with its (de)serialisation, and
small pure functions (``root_available``, ``parse_hhmm`` / ``in_window``, ``error_class`` …) plus the
per-task log file writer.  Nothing in this module starts a worker or touches the queue.

v0.12 本机问题 (the scheduler's waiting gates): ``free_space`` (the download drive's free space), ``net_target`` /
``net_reachable`` (a DNS lookup of the platform's host, or a TCP connection to the user's own proxy -- never an
HTTP request to a platform) and :class:`ProbeCache`, which runs those probes outside the scheduler lock and reuses
a result for ``PROBE_TTL`` seconds per target.

v0.14 (contract C2): a long task's ``transfer`` events live in runtime-only ``xfer_*`` fields (never in ``message``);
a small snapshot of them (``xfer``: name / state / done / total / uploaded / files) is saved with the task, taken at
each new state and when an attempt ends, so a paused or interrupted torrent shows its size and share after a restart
and the saved file does not change every second.  ``progress()`` counts bytes when a transfer total is known;
``display_progress()`` also counts the share of the file downloading now; ``current_speed()`` /
``current_up_speed()`` of a transfer task are its last reported rates (``XFER_SPEED_WINDOW``).  ``no_login``: the
platforms without a login (YouTube, BT), whose tasks never end as 需要登录 / 需要验证.

v0.16 (contract C8): three priority tiers, manual (``PRIORITY_NORMAL``) < automatic subscription update
(``PRIORITY_AUTO``) < bulk import (``PRIORITY_BULK``), told apart by :func:`priority_tier`.  (C9) ``error_reason``: a
short code of why the last attempt ended (``REASONS``, labels ``REASON_LABELS``; saved in tasks.json while set, older
versions ignore it); ``listing_settled`` (runtime only): this attempt's listing ended complete (a ``settled`` event).
"""
from __future__ import annotations

import copy
import inspect
import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import unquote, urlsplit

from . import durable as _durable
from . import platforms as _registry
from .errors import ErrorKind, classify_message
from .events import RATE_WAIT_MAX, TRANSFER_STATES
from .models import PLATFORM_LABELS, Platform, TaskSpec
from .router import _is_non_global_ip, _parse_noncanonical_ipv4, classify
from .settings import LOGIN_PLATFORMS, logs_dir
from .task_results import ResultHistory

_WIN32_CREATE_NO_WINDOW = 0x08000000


def _win32_creationflags(existing_flags: int = 0) -> int:
    """Bitwise-merge CREATE_NO_WINDOW into *existing_flags* on win32 without overwriting existing flags."""
    flags = int(existing_flags or 0)
    if sys.platform == "win32":
        flags |= int(getattr(subprocess, "CREATE_NO_WINDOW", _WIN32_CREATE_NO_WINDOW))
    return flags


def _accepts_creationflags(fn) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return True
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == "creationflags":
            return True
    return False


def _subprocess_nowindow_kwargs(kwargs: dict | None = None, *, existing_flags: int = 0, target_fn=None) -> dict:
    """Return subprocess kwargs with CREATE_NO_WINDOW merged on win32 while remaining compatible with narrow mocks."""
    out = dict(kwargs or {})
    merged = int(out.pop("creationflags", 0) or 0) | int(existing_flags or 0)
    if sys.platform == "win32":
        merged = _win32_creationflags(merged)
        if target_fn is None or _accepts_creationflags(target_fn):
            out["creationflags"] = merged
    elif merged and (target_fn is None or _accepts_creationflags(target_fn)):
        out["creationflags"] = merged
    return out


def _run_no_window(cmd, *args, **kwargs):
    fn = subprocess.run
    return fn(cmd, *args, **_subprocess_nowindow_kwargs(kwargs, target_fn=fn))


def _popen_no_window(cmd, *args, **kwargs):
    fn = subprocess.Popen
    return fn(cmd, *args, **_subprocess_nowindow_kwargs(kwargs, target_fn=fn))


def _check_output_no_window(cmd, *args, **kwargs):
    fn = subprocess.check_output
    return fn(cmd, *args, **_subprocess_nowindow_kwargs(kwargs, target_fn=fn))

_log = logging.getLogger("cozone.task_state")

QUEUED, RUNNING, DONE, FAILED, CANCELED, NEED_LOGIN, PAUSED = (
    "queued", "running", "done", "failed", "canceled", "need_login", "paused")
NEED_VERIFY = "need_verify"     # v0.11: a logged-in run hit a human verification; handled like NEED_LOGIN

STATUS_LABELS = {QUEUED: "排队中", RUNNING: "下载中", DONE: "完成", FAILED: "失败",
                 CANCELED: "已取消", NEED_LOGIN: "需要登录", NEED_VERIFY: "需要验证", PAUSED: "已暂停"}
# final outcomes (NEED_LOGIN / NEED_VERIFY stay actionable, PAUSED resumable)
FINISHED_STATUSES = (DONE, FAILED, CANCELED)

# task priority: the scheduler starts the lowest value first, FIFO (``TaskState.order``) within a value
PRIORITY_NORMAL = 0                     # manual tasks (input box, 订阅 dialog, tray menu)
PRIORITY_AUTO = 10                      # automatic subscription updates (timer): after everything manual
PRIORITY_BULK = 20                      # v0.16: bulk import rows, after the automatic updates
PRIORITY_TIERS = ("manual", "auto", "bulk")
# v0.16 (C9): why the last attempt ended, as a short code ('' = nothing special); saved with the task
REASONS = ("", "challenge", "soft_block", "anon_refused", "login_expired", "private", "process_lost")
REASON_LABELS = {"": "", "challenge": "需要验证账号", "soft_block": "请求被跳回首页", "anon_refused": "匿名访问受限",
                 "login_expired": "登录已失效", "private": "私密账号", "process_lost": "下载进程意外退出"}
PAUSED_NOTE = "已暂停（续传点已保留）"            # a RUNNING task paused by the user: its .part files stay
PAUSED_QUEUED_NOTE = "已暂停"                    # a QUEUED task parked by the user

SPEED_WINDOW = 3.0      # seconds of history used for the speed estimate
XFER_SPEED_WINDOW = 5.0     # v0.14: a transfer task's rates count this long after its last transfer event
CLOCK_TOLERANCE = 1e-6      # monotonic/wall clock comparison tolerance for Windows 15.625ms timer granularity
SHARE_MAX = 0.999           # v0.14 review core-4: a file downloading counts below a whole one until its file event
XFER_FIELDS = ("name", "state", "done", "total", "uploaded", "files")     # v0.14: the saved snapshot (``xfer``)
PLATFORM_FAIL_NOTE = "多次失败，可能是平台改版，请稍后再试或等待程序更新"
INTERRUPTED_NOTE = "上次未完成，已重新排队"      # message of a task that was RUNNING when the app closed
# a victim of a suspected platform change waits (QUEUED) while the extractors update (Scheduler); one saved that way
# (the app quit during the update) comes back as a plain queued task: the update never finished for it
AUTO_UPDATE_NOTE = "疑似平台改版：正在更新内核，完成后重新排队"
AUTO_UPDATE_LOST_NOTE = "上次自动更新内核未完成，已重新排队"
RESTORED_WAIT_MAX = 3600.0      # a saved retry wait (``not_before``) further ahead than this is not taken over
INCOMPLETE_PREFIX = "不完整："                   # listing was cut short (rate limit …): DONE, but not everything


def is_rate_limited(msg: str) -> bool:
    """Keyword fallback for errors without a ``kind`` (see ``core.errors.classify_message``)."""
    return classify_message(msg or "") == ErrorKind.RATE_LIMITED


def priority_tier(priority) -> str:
    """'manual' | 'auto' | 'bulk' of a task priority (junk -> 'manual'): below ``PRIORITY_AUTO`` manual, below
    ``PRIORITY_BULK`` an automatic subscription update, from there on a bulk import row."""
    if isinstance(priority, bool):
        return "manual"
    try:
        p = int(priority or 0)
    except (TypeError, ValueError):
        return "manual"
    if p >= PRIORITY_BULK:
        return "bulk"
    return "auto" if p >= PRIORITY_AUTO else "manual"


def reason_label(code) -> str:
    """The text of an ``error_reason`` code ('' for none or an unknown one)."""
    return REASON_LABELS.get(code, "") if isinstance(code, str) else ""


def root_available(out_dir: str) -> bool:
    """Whether the drive / share that ``out_dir`` lives on exists (the directory itself may be
    created later).  Relative paths and unparsable values count as available."""
    try:
        anchor = Path(str(out_dir or "")).anchor
        if not anchor:
            return True
        return os.path.exists(anchor)
    except Exception:  # noqa: BLE001
        return True


# ---------------------------------------------------------------- v0.12 本机问题: probes (module docstring)
GB = 1024 ** 3
# in the text of the downloader's 保留空间 refusal (nothing was written): the scheduler tells it from a full disk
RESERVE_TAG = "低于保留空间"
PROBE_TTL = 30.0                # a probe result is reused this long (per target)
PROBE_WAIT = 0.3                # the scheduler thread waits this long for a probe, then goes on ("unknown")
NET_PROBE_TIMEOUT = 5.0         # TCP connection to the user's proxy
# the host whose name lookup says "the network is back" for a platform (a DNS lookup only, no request); v0.14: BT's
# is the DHT's usual bootstrap host (looked up only, never contacted)
NET_PROBE_HOSTS = {"instagram": "www.instagram.com", "x": "x.com", "threads": "www.threads.com",
                   "weibo": "weibo.com", "bilibili": "www.bilibili.com", "douyin": "www.douyin.com",
                   "tiktok": "www.tiktok.com", "xiaohongshu": "www.xiaohongshu.com", "youtube": "www.youtube.com",
                   "bt": "router.bittorrent.com"}
# v0.17: the platforms added since name theirs in the registry (``net_host``; 「其他网站」 has none: nothing to check)
NET_PROBE_HOSTS.update({p.key: p.net_host for p in _registry.REGISTRY if p.since >= 17 and p.net_host})
# v0.14: the known platforms without a login (YouTube, BT; settings.LOGIN_PLATFORMS has the others): ``no_login``
_NO_LOGIN = frozenset(p.value for p in Platform if p != Platform.UNKNOWN) - frozenset(LOGIN_PLATFORMS)
_PROXY_PORTS = {"http": 80, "https": 443, "socks4": 1080, "socks4a": 1080, "socks5": 1080, "socks5h": 1080}


def root_key(out_dir: str) -> str:
    """The drive / share of ``out_dir`` (``C:\\``, ``\\\\server\\share\\``), case-folded; for a relative or
    unparsable path the folder itself.  The key of the root and disk gates."""
    try:
        anchor = Path(str(out_dir or "")).anchor
        if anchor:
            return os.path.normcase(anchor)
        return os.path.normcase(os.path.abspath(str(out_dir or ".")))
    except Exception:  # noqa: BLE001
        return str(out_dir or "")


def free_space(path) -> Optional[tuple[int, int]]:
    """``(free, total)`` bytes of the drive ``path`` lives on (its nearest existing folder).  None when that cannot be
    read or is not plausible (total 0, free > total: virtual / cloud drives): unknown never holds a task back."""
    try:
        p = Path(os.path.abspath(str(path or ".")))
        for _ in range(64):
            if p.exists() or p.parent == p:
                break
            p = p.parent
        u = shutil.disk_usage(str(p))
        free, total = int(u.free), int(u.total)
    except Exception:  # noqa: BLE001
        return None
    if total <= 0 or free < 0 or free > total:
        return None
    return free, total


def gb_text(n: float) -> str:
    """Bytes as 「1.2 GB」 (one decimal; 「2 GB」 for a whole number; below 0.1 GB 「37 MB」)."""
    n = max(0.0, float(n))
    v = round(n / GB, 1)
    return f"{v:g} GB" if v >= 0.1 else f"{round(n / (1024 * 1024))} MB"


def size_text(n) -> str:
    """v0.14: bytes as 「23.4 GB」 (from 1 GB on, one decimal, 「2 GB」 for a whole number), 「180 MB」, 「12 KB」 or
    「0 MB」 (a long task's DONE text)."""
    try:
        n = max(0.0, float(n or 0))
    except (TypeError, ValueError):
        n = 0.0
    if n >= GB:
        return f"{round(n / GB, 1):g} GB"
    if n >= 1024 * 1024 or n == 0:
        return f"{round(n / (1024 * 1024))} MB"
    return f"{max(1, round(n / 1024))} KB"


def no_login(platform) -> bool:
    """v0.14 (contract C3): ``platform`` is a known platform without a login (YouTube, BT): a NEED_LOGIN / NEED_VERIFY
    error of its tasks is PERMANENT (the worker's error event, the scheduler's fallback), never 需要登录 / 需要验证."""
    return str(platform or "") in _NO_LOGIN


def net_target(platform: str, proxy: str = "") -> tuple:
    """What the network probe of a task checks: ``("proxy", host, port)`` when it goes through the user's own proxy,
    else ``("dns", host)`` (its platform's host); ``()`` when there is nothing to check (unknown platform)."""
    if proxy:
        try:
            u = urlsplit(proxy if "://" in proxy else "http://" + proxy)
            host = u.hostname
            port = u.port or _PROXY_PORTS.get((u.scheme or "http").lower(), 80)
        except ValueError:
            host, port = None, 0
        if host:
            return ("proxy", host, int(port))
    host = NET_PROBE_HOSTS.get(str(platform or ""))
    return ("dns", host) if host else ()


def net_reachable(target: tuple) -> bool:
    """Probe ``target`` (``net_target``): a TCP connection to the proxy, or a name lookup of the host -- never an HTTP
    request.  True when it answers (also for an empty target)."""
    if not target:
        return True
    try:
        if target[0] == "proxy":
            with socket.create_connection((target[1], target[2]), timeout=NET_PROBE_TIMEOUT):
                return True
        socket.getaddrinfo(target[1], 443, type=socket.SOCK_STREAM)
        return True
    except (OSError, ValueError, IndexError):
        return False


class ProbeCache:
    """Results of slow local probes (the drive, its free space, the network) per key.  The scheduler asks it outside
    its lock: a result is reused for ``ttl`` seconds, one probe per key runs at a time (other callers wait for that
    one), and a caller that passes ``wait`` gets the last known result (None when there is none) once that many
    seconds passed -- the probe goes on in the background and fills the cache.  A probe that raises gives None."""

    def __init__(self, ttl: float = PROBE_TTL, *, clock: Optional[Callable[[], float]] = None):
        self.ttl = ttl
        self._clock = clock
        self._lock = threading.Lock()
        self._vals: dict = {}               # key -> (monotonic time, value)
        self._busy: dict = {}               # key -> threading.Event of the probe running for it

    def _now(self) -> float:
        return float(self._clock()) if self._clock is not None else time.monotonic()

    def get(self, key, fn: Callable[[], object], wait: Optional[float] = None):
        with self._lock:
            hit = self._vals.get(key)
            if hit is not None and self._now() - hit[0] + CLOCK_TOLERANCE < self.ttl:
                return hit[1]
            ev = self._busy.get(key)
            mine = ev is None
            if mine:
                ev = self._busy[key] = threading.Event()
        if mine:
            if wait is None:
                self._probe(key, fn, ev)
            else:
                threading.Thread(target=self._probe, args=(key, fn, ev), daemon=True, name="og-probe").start()
        ev.wait(wait)
        return self.peek(key)

    def _probe(self, key, fn, ev: threading.Event) -> None:
        try:
            v = fn()
        except Exception:  # noqa: BLE001 - a probe that fails is "unknown"
            v = None
        with self._lock:
            self._vals[key] = (self._now(), v)
            self._busy.pop(key, None)
        ev.set()

    def put(self, key, value) -> None:
        """A result some other check just found (fresh: the next ``get`` reuses it)."""
        with self._lock:
            self._vals[key] = (self._now(), value)

    def peek(self, key, default=None):
        """The last known result of ``key`` (any age), without probing."""
        with self._lock:
            hit = self._vals.get(key)
        return hit[1] if hit is not None else default

    def forget(self, key) -> None:
        """The next ``get`` probes again (a task just failed on it)."""
        with self._lock:
            self._vals.pop(key, None)


def _as_int(v, default: int) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _xfer_snapshot_of(x) -> dict:
    """v0.14: a saved ``xfer`` snapshot as ``XFER_FIELDS`` (hand-edited junk: '' / 0 / an unknown state -> ''), {} for
    anything that is none."""
    if not isinstance(x, dict):
        return {}
    name, state = x.get("name"), x.get("state")
    snap = {"name": name if isinstance(name, str) else "", "state": state if state in TRANSFER_STATES else ""}
    for k in ("done", "total", "uploaded", "files"):
        v = x.get(k)
        snap[k] = max(0, _as_int(v, 0)) if not isinstance(v, bool) else 0
    return snap if any(snap.values()) else {}


def parse_hhmm(s: str) -> int:
    """'02:30' -> 150 minutes; tolerant of junk (-> 0)."""
    try:
        h, m = str(s).strip().split(":")[:2]
        return (int(h) % 24) * 60 + int(m) % 60
    except (ValueError, AttributeError):
        return 0


def in_window(start: str, end: str, now_minutes: int) -> bool:
    """Whether minute-of-day ``now_minutes`` lies in [start, end); start == end means the whole
    day, start > end is an overnight range (23:00 -> 06:00)."""
    a, b = parse_hhmm(start), parse_hhmm(end)
    if a == b:
        return True
    if a < b:
        return a <= now_minutes < b
    return now_minutes >= a or now_minutes < b


_ERR_URL = re.compile(r"https?://\S+")
_ERR_NUM = re.compile(r"\d+")
_ERR_WS = re.compile(r"\s+")


def error_class(msg: str) -> str:
    """Normalise an error message so the same failure on different posts compares equal:
    first line, urls / digits replaced, whitespace collapsed, first 60 characters."""
    s = (msg or "").strip().splitlines()[0] if (msg or "").strip() else ""
    s = _ERR_URL.sub("<url>", s)
    s = _ERR_NUM.sub("#", s)
    s = _ERR_WS.sub(" ", s).strip().lower()
    return s[:60]


_HUMAN_ERR_ENOSPC_RE = re.compile(
    r"\benospc\b|\[(?:errno\s*28|winerror\s*(?:112|39))\]|no\s+space\s+left(?:\s+on\s+device)?|"
    r"not\s+enough\s+space\s+on\s+the\s+disk|disk\s*(?:is\s+)?full|database\s+or\s+disk\s+is\s+full|"
    r"磁盘空间不足|空间不足|低于保留空间",
    re.I,
)
_HUMAN_ERR_PERM_RE = re.compile(
    r"\b(?:permissionerror|eacces|eperm|erofs)\b|\[(?:errno\s*(?:13|1|30)|winerror\s*(?:5|32))\]|"
    r"permission\s+(?:denied|error)|access\s+is\s+denied|read-only\s+file\s+system|"
    r"没有写入权限|无写入权限|权限不足|只读文件系统|文件被占用",
    re.I,
)
_HUMAN_ERR_401_RE = re.compile(
    r"(?:(?:http(?:\s+error)?|status(?:\s+code)?|error|code)\s*[:=]?\s*401\b|^\s*401\b|"
    r"\b401\s*(?:unauthorized|error|:|：|$)|\bunauthorized\b|login_expired|login\s+required|"
    r"not\s+logged\s+in|cookie\s*(?:已)?失效|登录(?:状态)?已失效|需要登录)",
    re.I,
)
_HUMAN_ERR_403_RE = re.compile(
    r"(?:(?:http(?:\s+error)?|status(?:\s+code)?|error|code)\s*[:=]?\s*403\b|^\s*403\b|"
    r"\b403\s*(?:forbidden|error|:|：|$)|\bforbidden\b|访问受限|拒绝访问|拒绝匿名访问)",
    re.I,
)
_HUMAN_ERR_404_RE = re.compile(
    r"(?:(?:http(?:\s+error)?|status(?:\s+code)?|error|code)\s*[:=]?\s*404\b|^\s*404\b|"
    r"\b404\s*(?:not\s+found|error|:|：|$)|\bnot\s+found\b|video\s+unavailable|"
    r"resource\s+(?:deleted|removed)|does\s+not\s+exist|不存在|已删除|分享已取消|分享已失效|链接已失效)",
    re.I,
)
_HUMAN_ERR_429_RE = re.compile(
    r"(?:(?:http(?:\s+error)?|status(?:\s+code)?|error|code)\s*[:=]?\s*429\b|^\s*429\b|"
    r"\b429\s*(?:too\s+many|rate|error|:|：|$)|too\s+many\s+requests|rate[\s_-]*limit|"
    r"throttl(?:ed|ing)|请求过于频繁|触发限流|频次受限|风控)",
    re.I,
)
_HUMAN_ERR_SSL_RE = re.compile(
    r"\bsslerror\b|ssl\s*:\s*|certificate_verify_failed|certificate\s+verify\s+failed|ssl_error|"
    r"wrong_version_number|self[- ]signed\s+certificate|unable\s+to\s+get\s+local\s+issuer|"
    r"tls\s*(?:handshake|error|alert)|ssl\s*(?:handshake|error|证书|握手)|"
    r"\bssl\b.{0,24}\b(?:fail(?:ed|ure)?|error|cert(?:ificate)?|verify|verification|eof|handshake)\b|"
    r"证书验证失败|证书校验失败|证书错误",
    re.I,
)
_HUMAN_ERR_TIMEOUT_RE = re.compile(
    r"\b(?:timed\s*out|timeout|readtimeout|connecttimeout|etimedout|timeouterror)\b|"
    r"\[(?:winerror\s*10060|errno\s*110)\]|(?:连接|请求|读取|响应|网络)超时",
    re.I,
)
_HUMAN_ERR_NET_RE = re.compile(
    r"\b(?:proxyerror|connectionerror|connectionrefusederror|connectionreseterror|remotedisconnected|"
    r"nameresolutionerror)\b|unable\s+to\s+connect\s+to\s+proxy|connection\s+(?:refused|reset|aborted|closed)|"
    r"getaddrinfo\s+failed|failed\s+to\s+resolve|name\s+or\s+service\s+not\s+known|network\s+is\s+unreachable|"
    r"\[(?:winerror|errno)\s*(?:10051|10054|10061|10065)\]|连接被(?:重置|拒绝)|网络不可用|代理连接失败",
    re.I,
)
_HUMAN_ERR_5XX_RE = re.compile(
    r"(?:(?:http(?:\s+error)?|status(?:\s+code)?|error|code)\s*[:=]?\s*50[0234]\b|^\s*50[0234]\b|"
    r"\b50[0234]\s*(?:bad\s+gateway|service\s+unavailable|gateway\s+timeout|internal\s+server|error|:|：|$)|"
    r"bad\s+gateway|service\s+unavailable|gateway\s+timeout|internal\s+server\s+error)",
    re.I,
)

_HUMAN_ERROR_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (_HUMAN_ERR_ENOSPC_RE, "磁盘空间不足，请清理后重试"),
    (_HUMAN_ERR_PERM_RE, "目录无写入权限或文件被占用，请检查保存路径权限后重试"),
    (_HUMAN_ERR_401_RE, "登录凭据已失效，可更新站点凭据后重试"),
    (_HUMAN_ERR_403_RE, "访问受限，可更新站点凭据后重试"),
    (_HUMAN_ERR_404_RE, "目标资源不存在或已失效，请确认链接有效性"),
    (_HUMAN_ERR_429_RE, "请求过于频繁触发限流，请稍候再试"),
    (_HUMAN_ERR_SSL_RE, "SSL 证书校验失败，建议检查系统时间或代理设置后重试"),
    (_HUMAN_ERR_TIMEOUT_RE, "连接超时，建议检查代理或直接重试"),
    (_HUMAN_ERR_NET_RE, "网络连接异常，建议检查网络或代理设置后重试"),
    (_HUMAN_ERR_5XX_RE, "目标站点服务暂时异常，建议稍后重试"),
)


def format_human_error_hint(raw_error: str) -> str:
    """Translate raw transfer/network/OS errors into concise actionable Chinese hints.

    Raw error details are never mutated and remain intact for logs and diagnostics.
    """
    text = str(raw_error or "").strip()
    if not text:
        return ""
    for pattern, hint in _HUMAN_ERROR_RULES:
        if pattern.search(text):
            return hint
    scrubbed = redact_sensitive_text(text)
    first_line = next((ln.strip() for ln in scrubbed.splitlines() if ln.strip()), "")
    compact = _ERR_WS.sub(" ", first_line).strip()
    if len(compact) > 96:
        return compact[:95].rstrip() + "…"
    return compact


@dataclass
class TaskState:
    spec: TaskSpec
    status: str = QUEUED
    total: int = 0
    ok: int = 0
    skip: int = 0
    fail: int = 0
    message: str = ""
    cur_name: str = ""
    cur_done: int = 0
    cur_total: Optional[int] = None
    logs: list = field(default_factory=list)
    started: float = 0.0
    ended: float = 0.0
    folder: str = ""
    proc: Optional[subprocess.Popen] = None
    canceled: bool = False
    retries: int = 0                 # automatic retries used so far
    not_before: float = 0.0          # don't start before this time (auto retry delay; saved, v0.11)
    auto_updated: bool = False       # already re-queued once after an automatic extractor update
    bytes_done: int = 0              # bytes transferred by this task (all attempts)
    speed: float = 0.0               # bytes/s, 0 when idle
    last_bytes_at: float = 0.0       # monotonic time of the last bytes event
    incomplete: bool = False         # finished, but the listing was cut short (ErrorKind.INCOMPLETE)
    error_kind: str = ""             # ErrorKind value of the failure that ended the last attempt ('' = none)
    priority: int = PRIORITY_NORMAL  # lower starts first (PRIORITY_AUTO for automatic subscription updates)
    order: Optional[int] = None      # FIFO position within a priority (None until the scheduler assigns one)
    pausing: bool = False            # pause() asked while RUNNING: the worker is being killed, keep its .part
    # the previous attempt was cut short by an exit / crash: the next run ignores "只补新内容" once, so a
    # first full run that was interrupted cannot be closed by the incremental stop with a permanent gap
    interrupted: bool = False
    # v0.11 watchdog (runtime only, never saved): monotonic time of the worker's last event, and the flag the
    # watchdog sets right before it kills a worker that went silent
    last_event_at: float = 0.0
    stalled: bool = False
    # folders the running attempt saved new files in (runtime only): a cut-short attempt marks them incomplete
    saved_folders: dict = field(default_factory=dict, repr=False)
    # v0.13: of ``ok``, the side files (``Emitter.side``: no listing's files) and the files of folders whose listing
    # settled (``Emitter.settled``) - neither leaves a gap (``cut_short``); reset with ``ok``
    side_ok: int = 0
    settled_ok: int = 0
    # v0.12 本机问题 (runtime only): the gate a QUEUED task waits at ("disk" / "root" / "net", '' = none; also in
    # ``to_dict`` while set), attempts in a row that hit a full disk before saving anything, released from the
    # network gate after a probe passed (its next network error asks the probe again: the release's answer, while it
    # is fresh, makes it an ordinary failure), and the kind a share short link resolved to (the worker's ``route``
    # event); ``disk_waited``: the drive (``root_key``) whose disk gate this run waited at ('' = none; while it is
    # queued or runs on that drive, the drive's shortage stays announced - one moved to another 下载目录 keeps none,
    # final review regr3 diskmodel-5); ``disk_hit``: the drive an attempt of this run hit full itself (while it is
    # queued or runs again there, no other task's DONE ends that shortage); ``band_need``: the size of the file the
    # 保留空间 check refused just above 保留空间 (a band wait, 0 = none): while it is queued again, the next such
    # refusal on its drive holds it at once (no listing of its profile to be refused again; saved with a queued task,
    # final review regr3 scheduler-1; an attempt that saves files clears it, regr4 scheduler-3)
    local_wait: str = ""
    bandwidth_wait: Optional[dict] = None  # runtime only; excluded from to_dict/from_dict
    disk_strikes: int = 0
    net_probed: bool = False
    resolved_kind: str = ""
    disk_waited: str = ""
    disk_hit: str = ""
    band_need: int = 0
    # new files of the earlier attempts of this run (runtime only): a wait at a gate of this machine, an automatic
    # retry or 继续 starts the next attempt with the counters at 0 (``Scheduler._requeue``); see ``ok_run``
    ok_before: int = 0
    # v0.14 (contract C2) a long task's last ``transfer`` event (runtime only, never in ``message``): the torrent's
    # name, state (events.TRANSFER_STATES), wanted bytes on disk / in all, rates (bytes / s), uploaded bytes, peers /
    # seeds, seconds left (None = unknown), wanted files, the bottleneck hint; ``xfer_at``: monotonic time of that
    # event; ``xfer_got``: the attempt's ``got`` so far (``bytes_done`` grows by its increments only)
    xfer_name: str = ""
    xfer_state: str = ""
    xfer_done: int = 0
    xfer_total: int = 0
    xfer_down: float = 0.0
    xfer_up: float = 0.0
    xfer_uploaded: int = 0
    xfer_peers: int = 0
    xfer_seeds: int = 0
    xfer_eta: Optional[int] = None
    xfer_files: int = 0
    xfer_hint: str = ""
    xfer_at: float = 0.0
    xfer_got: int = 0
    # ... and its snapshot (``XFER_FIELDS``; saved as ``xfer`` while set): taken at a new state and when an attempt ends
    xfer: dict = field(default_factory=dict)
    # v0.14 (contract C3, runtime only) the stop this long task's worker was asked for (events.STOP_WHYS, '' = none;
    # the task line shows the stop's note meanwhile) and the worker whose stdin takes control lines (spec fed)
    stopping: str = ""
    ctl_proc: Optional[object] = field(default=None, repr=False)
    _file_bytes: dict = field(default_factory=dict, repr=False)
    _hist: list = field(default_factory=list, repr=False)
    # v0.14 review core-4 (runtime only): the size of every file / stream downloading now (its ``bytes`` events, since
    # the last file event), the attempt's highest completed-file share and whether ``bytes`` events came through
    # ``Scheduler._track_bytes`` (else ``cur_*`` alone tell)
    _file_totals: dict = field(default_factory=dict, repr=False)
    _bar: float = field(default=0.0, repr=False)
    _tracked: bool = field(default=False, repr=False)
    # v0.16 (C9): why the last attempt ended (``REASONS``; saved while set, cleared by a new attempt), and (runtime
    # only) this attempt's listing ended complete - the bar may show a ratio (core/task_display.py)
    error_reason: str = ""
    listing_settled: bool = False
    result_history: ResultHistory = field(default_factory=ResultHistory, repr=False)

    @property
    def id(self) -> str:
        return self.spec.id

    @property
    def finished(self) -> int:
        return self.ok + self.skip + self.fail

    @property
    def ok_run(self) -> int:
        """New files of this run, all attempts together (the batch notice, the subscription's 上次新增); ``ok`` and
        the task's message count the last attempt only."""
        return self.ok_before + self.ok

    @property
    def active(self) -> bool:
        return self.status in (QUEUED, RUNNING)

    @property
    def unfinished(self) -> bool:
        """Still has work to do: queued, running or paused (a paused task resumes where it stopped)."""
        return self.status in (QUEUED, RUNNING, PAUSED)

    def progress(self) -> float:
        """Finished files / files (1.0 once DONE).  v0.14: by bytes when a transfer total is known (a torrent)."""
        if self.status == DONE:
            return 1.0
        if self.xfer_total > 0:
            return min(1.0, max(0, self.xfer_done) / self.xfer_total)
        if self.total <= 0:
            return 0.0
        return min(1.0, self.finished / self.total)

    def inflight(self) -> tuple[int, int]:
        """v0.14 review core-4: (bytes, size) of what is downloading now - every file / stream with a known size since
        the last file event (the video and the audio stream of one video in parallel), else the last ``bytes`` event's
        (``cur_*``)."""
        if self._tracked:
            items = [(self._file_bytes.get(n, 0), t) for n, t in list(self._file_totals.items())]
        else:
            items = [(self.cur_done, self.cur_total)]
        done = size = 0
        for d, t in items:
            t = int(t or 0)
            if t > 0:
                size += t
                done += max(0, min(int(d or 0), t))
        return done, size

    def display_progress(self) -> float:
        """v0.14: ``progress()`` for the progress bar, with the share of what downloads now (``inflight``) while a
        task without a transfer total runs: one big video no longer sits at 0 % until it is done.  v0.14 review core-4:
        the share of all its streams together (it jumped between the video and the audio stream), held below the whole
        file until its file event (it fell to 0 % at each stream's end and during the merge). The floor is in file
        shares, so discovering more files can lower the percentage. ``progress()`` keeps its meaning (finished files)."""
        p = self.progress()
        if self.status != RUNNING or self.xfer_total > 0 or self.total <= 0:
            return p
        try:
            done, size = self.inflight()
        except (TypeError, ValueError):
            return p
        value = p
        if size > 0:
            value = max(p, min(1.0, (self.finished + min(done / size, SHARE_MAX)) / self.total))
        self._bar = max(value * self.total, float(self._bar or 0.0))
        return min(1.0, self._bar / self.total)

    def end_streams(self, name: str) -> None:
        """v0.14 review core-4: a file event of ``name``: its bytes and every stream that came through leave the
        running share, even when a stream failed before completing (``.fv.m4v`` / ``.f137.mp4.ogstream``)."""
        self._file_totals.pop(name, None)
        stem = os.path.splitext(name)[0]
        for n, t in list(self._file_totals.items()):
            suffix = n[len(stem):] if n.startswith(stem) else ""
            belongs = re.fullmatch(r"\.(?:fv\.m4v|fa\.m4a|f\d+(?:-[a-z0-9]+)?\.[a-z0-9]+(?:\.ogstream)?)",
                                   suffix, re.IGNORECASE)
            if belongs or (t and int(self._file_bytes.get(n, 0) or 0) >= int(t)):
                self._file_totals.pop(n, None)

    def reset_streams(self) -> None:
        """A new attempt: no running share, the bar starts again from the attempt's own progress."""
        self._file_totals.clear()
        self._bar = 0.0
        self._tracked = False

    def current_speed(self, *, now: Optional[float] = None) -> float:
        """Speed for display: drops to 0 when no bytes arrived recently.  v0.14: a transfer task's (a torrent's) is the
        download rate of its last transfer event, for ``XFER_SPEED_WINDOW`` seconds."""
        now_m = time.monotonic() if now is None else float(now)
        if self.status == RUNNING and self.xfer_at:
            return float(self.xfer_down) if now_m - self.xfer_at <= XFER_SPEED_WINDOW + CLOCK_TOLERANCE else 0.0
        if self.status != RUNNING or now_m - self.last_bytes_at > SPEED_WINDOW + CLOCK_TOLERANCE:
            return 0.0
        return self.speed

    def current_up_speed(self, *, now: Optional[float] = None) -> float:
        """v0.14: a transfer task's upload rate (its last transfer event, ``XFER_SPEED_WINDOW``); 0 for every other."""
        now_m = time.monotonic() if now is None else float(now)
        if self.status != RUNNING or not self.xfer_at or now_m - self.xfer_at > XFER_SPEED_WINDOW + CLOCK_TOLERANCE:
            return 0.0
        return float(self.xfer_up)

    def xfer_snapshot(self) -> dict:
        """v0.14: the ``XFER_FIELDS`` of the last transfer event (what ``xfer`` saves)."""
        return {"name": self.xfer_name, "state": self.xfer_state, "done": int(self.xfer_done),
                "total": int(self.xfer_total), "uploaded": int(self.xfer_uploaded), "files": int(self.xfer_files)}

    # ------------------------------------------------------------ persistence
    def to_dict(self, *, include_results: bool = True) -> dict:
        d = {"spec": self.spec.to_dict(), "status": self.status, "total": self.total, "ok": self.ok,
             "skip": self.skip, "fail": self.fail, "message": _diagnostic_message(self.spec, self.message),
             "folder": self.folder,
             "started": self.started, "ended": self.ended, "bytes_done": self.bytes_done,
             "retries": self.retries, "auto_updated": self.auto_updated, "incomplete": self.incomplete,
             "error_kind": self.error_kind, "priority": self.priority, "order": self.order,
             "interrupted": self.interrupted, "not_before": self.not_before}
        d["spec"]["options"].pop("rescan", None)     # (an attempt's runtime flag, never a saved choice)
        if self.local_wait:                 # v0.12: a QUEUED task waiting for this machine (not read back)
            d["local_wait"] = self.local_wait
        if self.band_need and self.status == QUEUED:
            d["band_need"] = int(self.band_need)
        for k in ("side_ok", "settled_ok"):   # v0.13: like ``ok`` (only when set: older files lack them)
            if getattr(self, k):
                d[k] = int(getattr(self, k))
        if self.xfer:                         # v0.14: a long task's snapshot (v0.13 does not read it)
            d["xfer"] = dict(self.xfer)
        if self.error_reason in REASONS and self.error_reason:   # v0.16 (v0.15 does not read it)
            d["error_reason"] = self.error_reason
        if include_results and (self.result_history.records or self.result_history.omitted or self.result_history.unavailable):
            d["result_history"] = self.result_history.to_value()
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "TaskState":
        st = cls(TaskSpec.from_dict(d["spec"]))
        st.result_history = ResultHistory.from_value(d.get("result_history"))
        for k in ("total", "ok", "skip", "fail", "message", "folder", "started", "ended", "bytes_done"):
            if k in d:
                setattr(st, k, d[k])
        st.retries = int(d.get("retries") or 0)             # optional: older tasks.json lacks them
        st.side_ok = max(0, _as_int(d.get("side_ok"), 0))
        st.settled_ok = max(0, _as_int(d.get("settled_ok"), 0))
        st.auto_updated = bool(d.get("auto_updated", False))
        st.incomplete = bool(d.get("incomplete", False))
        st.error_kind = str(d.get("error_kind") or "")
        reason = d.get("error_reason")
        st.error_reason = reason if isinstance(reason, str) and reason in REASONS else ""
        st.priority = _as_int(d.get("priority"), PRIORITY_NORMAL)
        st.order = _as_int(d["order"], 0) if d.get("order") is not None else None
        st.interrupted = bool(d.get("interrupted", False))
        # an automatic retry's wait (wall clock) goes on after a restart / a takeover; one that is over is dropped, and
        # so is one too far ahead to be real (the system clock was set back meanwhile)
        try:
            nb = float(d.get("not_before") or 0.0)
        except (TypeError, ValueError):
            nb = 0.0
        st.not_before = nb if 0.0 < nb - time.time() <= RESTORED_WAIT_MAX + CLOCK_TOLERANCE else 0.0
        status = d.get("status", QUEUED)
        if status == RUNNING:          # interrupted by the previous exit (crash: shutdown() re-queues itself)
            status, st.message = QUEUED, INTERRUPTED_NOTE
            st.mark_interrupted()
        elif status == QUEUED and st.message == AUTO_UPDATE_NOTE:
            # saved while the automatic extractor update ran: that update never finished for it, so it is an
            # ordinary queued task again (its own retries, and a new update may be tried if it fails the same way)
            st.message, st.auto_updated, st.retries, st.not_before = AUTO_UPDATE_LOST_NOTE, False, 0, 0.0
        st.status = status             # PAUSED stays PAUSED: the user parked it on purpose
        if status == QUEUED:
            st.band_need = max(0, _as_int(d.get("band_need"), 0))
        snap = _xfer_snapshot_of(d.get("xfer"))
        if snap:                       # v0.14: a long task's size and share before its next run
            st.xfer = snap
            st.xfer_name, st.xfer_state, st.xfer_files = snap["name"], snap["state"], snap["files"]
            st.xfer_done, st.xfer_total, st.xfer_uploaded = snap["done"], snap["total"], snap["uploaded"]
        return st

    def mark_interrupted(self, reset_counters: bool = True) -> None:
        """The running attempt was cut short (exit / crash, or the user's 暂停 / 取消 / 暂停本平台 killed the
        worker): make the next attempt a full scan (see ``interrupted``).  ``reset_counters`` (the exit /
        crash path, which re-queues at once) also forgets the counters of the cut-short attempt, which would
        otherwise be shown as the new run's result; a paused / cancelled task keeps them visible until 继续 /
        重试 re-queues it (``Scheduler._requeue`` zeroes them then)."""
        self.interrupted = True
        if not reset_counters:
            return
        self.saved_folders.clear()
        self.total = self.ok = self.skip = self.fail = 0
        self.side_ok = self.settled_ok = 0
        self.bytes_done = 0
        self.cur_name, self.cur_done, self.cur_total = "", 0, None
        self.reset_streams()
        self.speed = 0.0

    @property
    def cut_short(self) -> bool:
        """Whether killing the running worker now leaves a gap an incremental run could never close: new
        files were saved (``ok > 0``), so "只补新内容" would stop right at them next time.  Skipped / failed
        files alone leave nothing new on disk.  v0.13: nor do side files (``side_ok``) and the files of folders whose
        listing settled (``settled_ok``)."""
        return self.ok - self.side_ok - self.settled_ok > 0

    @property
    def login_problem(self) -> str:
        """``need_login`` / ``need_verify`` when the last attempt ended with that problem -- also a task that
        finished DONE after saving some files (a login that expired half-way); '' otherwise."""
        if self.status == NEED_LOGIN:
            return NEED_LOGIN
        if self.status == NEED_VERIFY:
            return NEED_VERIFY
        if self.status == DONE and self.error_kind in (NEED_LOGIN, NEED_VERIFY):
            return self.error_kind
        return ""

    def rebind_source_url(self, new_url: str) -> str:
        """Validate *new_url* as a public HTTP(S) URL and rebind this task in-place while preserving output/.part."""
        return rebind_task_state_source_url(self, new_url)


_REBIND_HOST_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_REBIND_FORBIDDEN_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".home.arpa",
    ".lan",
    ".corp",
    ".intranet",
    ".arpa",
)
_EXPIRED_DIRECT_LINK_HINTS = (
    "403",
    "410",
    "expired",
    "forbidden",
    "gone",
    "signature",
    "过期",
    "失效",
    "签名",
    "拒绝访问",
    "拒绝匿名访问",
    "接管下载未完成",
)


def validate_rebind_source_url(new_url: str) -> str:
    """Validate *new_url* for in-place direct-link refresh: public http/https only, no BT/magnet, no SSRF."""
    if not isinstance(new_url, str):
        raise ValueError("直链地址无效：必须为字符串")
    raw = new_url.strip()
    if not raw:
        raise ValueError("直链地址不能为空")
    if len(raw.encode("utf-8", errors="replace")) > 8192:
        raise ValueError("直链地址过长")
    if any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in raw) or "\\" in raw:
        raise ValueError("直链地址包含非法控制字符或空白字符")

    from .bt_policy import bt_disabled_reason

    low = raw.lower()
    if low.startswith("magnet:") or low.endswith(".torrent"):
        reason = bt_disabled_reason(raw)
        raise ValueError(reason or "直链重绑仅支持 HTTP(S)，拒绝 BT / magnet 协议")

    try:
        parsed = urlsplit(raw)
    except ValueError as exc:
        raise ValueError("直链地址格式无效") from exc

    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"直链重绑仅支持 http/https 公网地址（不支持协议：{scheme or '未知'}）")
    if not parsed.netloc:
        raise ValueError("直链地址缺少主机名")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("直链地址不允许内嵌账号密码凭据")
    if "%" in parsed.netloc:
        raise ValueError("直链地址不允许包含 IPv6 作用域标识")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("直链地址端口无效") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("直链地址端口超出有效范围")

    route = classify(raw)
    bt_reason = bt_disabled_reason(route)
    if bt_reason or route.platform == Platform.BT:
        raise ValueError(bt_reason or "直链重绑不支持 BT / 磁力链接")

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or host == "localhost" or host.endswith(_REBIND_FORBIDDEN_SUFFIXES):
        raise ValueError(f"拒绝本地或内网主机地址（SSRF 防护）：{host or '空主机'}")

    ip_obj = None
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = _parse_noncanonical_ipv4(host)

    if ip_obj is not None:
        if _is_non_global_ip(ip_obj):
            raise ValueError(f"拒绝私网、回环或保留 IP 地址（SSRF 防护）：{host}")
    else:
        try:
            ascii_host = host.encode("idna").decode("ascii").lower()
        except UnicodeError as exc:
            raise ValueError("直链主机名 IDNA 编码无效") from exc
        labels = ascii_host.split(".")
        if (
            len(ascii_host) > 253
            or len(labels) < 2
            or any(not _REBIND_HOST_LABEL_RE.fullmatch(lbl) for lbl in labels)
            or labels[-1].isdigit()
        ):
            raise ValueError(f"直链主机名不是合法的公网域名：{host}")

    return raw


def is_expired_direct_link_task(st: Optional[TaskState]) -> bool:
    """Whether *st* looks like a failed/interrupted HTTP(S) direct-link task eligible for CDN URL refresh."""
    if st is None or getattr(st, "spec", None) is None:
        return False
    plat = str(getattr(st.spec, "platform", "") or "")
    url = str(getattr(st.spec, "url", "") or "").strip()
    if plat == "bt" or not url.lower().startswith(("http://", "https://")):
        return False
    if st.status not in (FAILED, PAUSED):
        return False
    media = getattr(getattr(st.spec, "options", None), "media", None)
    is_direct_surface = plat in ("sites", "unknown") or (
        isinstance(media, dict) and ("browser_takeover" in media or "candidate" in media)
    )
    msg_blob = f"{st.message or ''} {' '.join(str(m) for _t, _l, m in (st.logs or [])[-8:])}".lower()
    if any(tok in msg_blob for tok in _EXPIRED_DIRECT_LINK_HINTS):
        return True
    return bool(is_direct_surface and st.status == FAILED)


def _derive_pinned_direct_filename(st: TaskState, old_url: str, clean_url: str) -> str:
    media = getattr(getattr(st.spec, "options", None), "media", None)
    if isinstance(media, dict) and isinstance(media.get("browser_takeover"), dict):
        bt_fn = str(media["browser_takeover"].get("filename") or "").strip()
        if bt_fn:
            return os.path.basename(bt_fn)
    cur = str(getattr(st, "cur_name", "") or "").strip()
    if cur and not cur.lower().startswith(("http://", "https://")):
        base_cur = os.path.basename(cur)
        if base_cur.lower().endswith(".part") and len(base_cur) > 5:
            base_cur = base_cur[:-5]
        if base_cur:
            return base_cur
    folder = str(getattr(st, "folder", "") or "").strip()
    if folder:
        fp = Path(folder)
        if fp.is_dir():
            try:
                parts = [p for p in fp.iterdir() if p.is_file() and p.name.lower().endswith(".part") and len(p.name) > 5]
                if len(parts) == 1:
                    return parts[0].name[:-5]
            except OSError:
                pass
    for candidate_url in (old_url, clean_url):
        if candidate_url:
            leaf = os.path.basename(unquote(urlsplit(candidate_url).path or "")).strip()
            if leaf and leaf not in (".", ".."):
                return leaf
    return ""


def _locate_existing_part_file(st: TaskState, pinned_fname: str) -> Optional[Path]:
    from .post_process import categorize_takeover_subdir

    candidates: list[Path] = []
    folder = str(getattr(st, "folder", "") or "").strip()
    out_dir = str(getattr(st.spec, "out_dir", "") or "").strip()
    if folder:
        fp = Path(folder)
        if pinned_fname:
            candidates.append(fp / f"{pinned_fname}.part")
        elif fp.is_dir():
            try:
                parts = [p for p in fp.iterdir() if p.is_file() and p.name.lower().endswith(".part")]
                if len(parts) == 1:
                    candidates.append(parts[0])
            except OSError:
                pass
    if out_dir and pinned_fname:
        root = Path(os.path.normpath(out_dir))
        cat = categorize_takeover_subdir(pinned_fname)
        candidates.append(root / "sites" / "media" / f"{pinned_fname}.part")
        candidates.append(root / "sites" / cat / f"{pinned_fname}.part")
        candidates.append(root / f"{pinned_fname}.part")
    for cand in candidates:
        try:
            if cand.is_file():
                return cand
        except OSError:
            continue
    return None


def _refresh_part_sidecar_for_rebind(part_path: Path, clean_url: str) -> None:
    """Keep total size & chunk CRCs in <name>.part.json while clearing stale ETag/Last-Modified from expired token."""
    side = part_path.with_name(part_path.name + ".json")
    try:
        if not side.is_file():
            return
        raw = ""
        for attempt in range(4):
            try:
                raw = side.read_text("utf-8")
                break
            except OSError as exc:
                if attempt >= 3 or not _durable.is_busy(exc):
                    raise
                time.sleep(0.01 * (attempt + 1))
        info = json.loads(raw)
        if not isinstance(info, dict):
            return
        info["host"] = (urlsplit(clean_url).netloc or "").lower()
        info["etag"] = None
        info["last_modified"] = None
        _durable.atomic_write_text(
            side,
            json.dumps(info, ensure_ascii=False),
            encoding="utf-8",
            retries=_durable.BACKGROUND_RETRIES,
            max_wait=_durable.BACKGROUND_MAX_WAIT,
        )
    except (OSError, ValueError):
        pass


def rebind_task_state_source_url(st: TaskState, new_url: str) -> str:
    """Update *st* in-place with a refreshed public HTTP(S) URL, preserving output path and .part resume state."""
    if not isinstance(st, TaskState) or getattr(st, "spec", None) is None:
        raise TypeError("st 必须是有效的 TaskState")
    if st.spec.platform == "bt" or str(st.spec.url or "").lstrip().lower().startswith("magnet:"):
        raise ValueError("BT / 磁力任务不支持直链源地址重绑")
    if st.status == DONE:
        raise ValueError("已完成任务无需重绑直链源地址")

    clean_url = validate_rebind_source_url(new_url)
    old_url = str(st.spec.url or "")
    orig_out_dir = str(st.spec.out_dir or "")
    orig_folder = str(st.folder or "")
    pinned_fname = _derive_pinned_direct_filename(st, old_url, clean_url)
    part_path = _locate_existing_part_file(st, pinned_fname)
    part_bytes = 0
    if part_path is not None:
        if not pinned_fname and part_path.name.lower().endswith(".part") and len(part_path.name) > 5:
            pinned_fname = part_path.name[:-5]
        _refresh_part_sidecar_for_rebind(part_path, clean_url)
        try:
            part_bytes = max(0, int(part_path.stat().st_size))
        except OSError:
            part_bytes = 0
        if not orig_folder:
            orig_folder = str(part_path.parent)

    st.spec.url = clean_url
    st.spec.out_dir = orig_out_dir
    st._rebind_pinned_out_dir = orig_out_dir
    st._rebind_part_bytes = part_bytes
    if orig_folder:
        st.folder = orig_folder
    if pinned_fname and not st.cur_name:
        st.cur_name = pinned_fname
    if part_bytes > 0:
        st.cur_done = max(int(st.cur_done or 0), part_bytes)
        st.bytes_done = max(int(st.bytes_done or 0), part_bytes)

    opts = getattr(st.spec, "options", None)
    if opts is not None:
        from .media_discovery import MediaCandidate
        from .media_options import kind_for_extension
        from .post_process import categorize_takeover_subdir

        media = copy.deepcopy(opts.media) if isinstance(getattr(opts, "media", None), dict) else {}
        auto_cat = False
        if orig_out_dir and pinned_fname:
            root = Path(os.path.normpath(orig_out_dir))
            cat_dir = root / "sites" / categorize_takeover_subdir(pinned_fname)
            if part_path is not None and part_path.parent == cat_dir and categorize_takeover_subdir(pinned_fname) != "media":
                auto_cat = True
            elif orig_folder and os.path.normcase(os.path.normpath(orig_folder)) == os.path.normcase(str(cat_dir)) and categorize_takeover_subdir(pinned_fname) != "media":
                auto_cat = True

        if isinstance(media.get("browser_takeover"), dict):
            bt_cfg = dict(media["browser_takeover"])
            bt_cfg["url"] = clean_url
            if pinned_fname and not str(bt_cfg.get("filename") or "").strip():
                bt_cfg["filename"] = pinned_fname
            media["browser_takeover"] = bt_cfg

        if isinstance(media.get("candidate"), dict):
            cand_dict = dict(media["candidate"])
            cand_dict["url"] = clean_url
            media["candidate"] = cand_dict
            cand_kind = str(cand_dict.get("kind") or "")
            if (
                "browser_takeover" not in media
                and "collection" not in media
                and cand_kind in ("image", "video", "audio", "subtitle", "document")
                and pinned_fname
            ):
                media["browser_takeover"] = {
                    "url": clean_url,
                    "filename": pinned_fname,
                    "auto_categorize": auto_cat,
                }
        elif not media and st.spec.platform in ("sites", "unknown") and pinned_fname:
            ext_kind = kind_for_extension(pinned_fname)
            cand_kind = ext_kind if ext_kind in ("image", "video", "audio", "document") else "document"
            in_sites_tree = False
            if orig_out_dir:
                sites_root = os.path.normcase(str(Path(os.path.normpath(orig_out_dir)) / "sites"))
                if part_path is not None and os.path.normcase(str(part_path)).startswith(sites_root):
                    in_sites_tree = True
                elif orig_folder and os.path.normcase(os.path.normpath(orig_folder)).startswith(sites_root):
                    in_sites_tree = True
                elif not orig_folder and part_path is None:
                    in_sites_tree = True
            if in_sites_tree:
                try:
                    cand_obj = MediaCandidate(
                        url=clean_url,
                        kind=cand_kind,
                        title=pinned_fname,
                        evidence=("rebind-direct-url",),
                    )
                    media = {
                        "version": 1,
                        "selected": True,
                        "candidate": cand_obj.to_dict(),
                        "browser_takeover": {
                            "url": clean_url,
                            "filename": pinned_fname,
                            "auto_categorize": auto_cat,
                        },
                    }
                    st.spec.platform = "sites"
                    st.spec.kind = "single"
                    st.spec.cookies = None
                except ValueError:
                    pass

        if media:
            opts.media = media

    return clean_url


def rebind_task_source_url(
    task_or_owner,
    new_url_or_task_id: str,
    maybe_new_url: Optional[str] = None,
):
    """Rebind a task's expired direct-link URL while preserving its output path and .part partial download.

    Supports both ``rebind_task_source_url(task_state, new_url)`` and
    ``rebind_task_source_url(scheduler_or_mapping, task_id, new_url)``.
    """
    if maybe_new_url is None:
        if isinstance(task_or_owner, TaskState):
            rebind_task_state_source_url(task_or_owner, new_url_or_task_id)
            return task_or_owner
        raise TypeError("两参数调用需传入 (TaskState, new_url)；按 task_id 重绑请调用 sched.rebind_task_source_url(task_id, new_url)")
    rebind_fn = getattr(task_or_owner, "rebind_task_source_url", None)
    if callable(rebind_fn):
        return rebind_fn(new_url_or_task_id, maybe_new_url)
    if isinstance(task_or_owner, dict):
        st = task_or_owner.get(new_url_or_task_id)
        if st is None:
            raise KeyError(f"未找到任务: {new_url_or_task_id}")
        rebind_task_state_source_url(st, maybe_new_url)
        return st
    tasks_map = getattr(task_or_owner, "tasks", None)
    if isinstance(tasks_map, dict):
        st = tasks_map.get(new_url_or_task_id)
        if st is None:
            raise KeyError(f"未找到任务: {new_url_or_task_id}")
        rebind_task_state_source_url(st, maybe_new_url)
        return st
    raise TypeError("不支持的任务容器类型")


# gallery-dl waits out a rate limit inside the worker ("[twitter] Waiting for 5 minutes until 21:10:08
# (rate limit)" / "Waiting until 21:10:08 (rate limit)"): the task keeps RUNNING, so the scheduler learns
# about the throttling from this log line and cools the platform down for the same period (soak F7).
_RATE_WAIT = re.compile(
    r"\bWaiting(?:\s+for\s+(\d+(?:\.\d+)?)\s*(second|minute|hour)s?)?"
    r"(?:\s+until\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?[^\n]*?rate.?limit", re.I)
_UNIT_SECONDS = {"second": 1.0, "minute": 60.0, "hour": 3600.0}
_RATE_HOURS = re.compile(r"\bWaiting\s+for\s+(\d+)h(?:\s+(\d+)min)?[^\n]*?rate.?limit", re.I)
# RATE_WAIT_MAX (core/events.py, 6 h): never cool a platform down for longer than this from one log line


def parse_rate_limit_wait(msg: str, now: Optional[float] = None, *, platform: str = "instagram") -> Optional[float]:
    """Seconds a worker announced it is waiting for a rate limit (``None`` when ``msg`` is no such line).

    Understands gallery-dl's "Waiting for N minutes until HH:MM:SS (rate limit)" and the shorter
    "Waiting until HH:MM:SS (rate limit)"; the clock form is resolved against local ``now`` (a time earlier
    than now means tomorrow).  Returns at least 1 s and at most :data:`RATE_WAIT_MAX`."""
    text = msg or ""
    maximum = 86400.0 if platform == "tumblr" else RATE_WAIT_MAX
    # Instagram's existing 429 detection stays pinned; the other extractors use HTTP's reason phrase too.
    if platform != "instagram":
        text = re.sub(r"\((?:429\s+)?Too Many Requests\)", "(rate limit)", text, flags=re.I)
    hours = _RATE_HOURS.search(text)
    if hours:
        return max(1.0, min(maximum, float(hours[1]) * 3600 + float(hours[2] or 0) * 60))
    m = _RATE_WAIT.search(text)
    if not m:
        return None
    amount, unit, hh, mm, ss = m.groups()
    wait: Optional[float] = None
    if amount and unit:
        wait = float(amount) * _UNIT_SECONDS[unit.lower()]
    elif hh is not None:
        now = time.time() if now is None else now
        lt = time.localtime(now)
        target = int(hh) * 3600 + int(mm) * 60 + int(ss or 0)
        cur = lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec
        wait = float(target - cur if target >= cur else target - cur + 86400)
    if wait is None:
        return None
    return max(1.0, min(maximum, wait))


def _platform_label(p: str) -> str:
    try:
        return PLATFORM_LABELS[Platform(p)]
    except (ValueError, KeyError):
        return p


def _url_key(url: str) -> str:
    """Same link -> same key (``Route.key``, as ``subscriptions.sub_key``): the scheduler's duplicate check."""
    r = classify(url)
    if r.platform.value != "unknown" and r.ident:
        return r.key()
    if r.platform.value in ("unknown", "sites") and ("://" in url or "." in url.split("/", 1)[0]):
        from .sites import url_key
        return url_key(url)
    return url.strip().rstrip("/").lower()


_MEDIA_LOG_URL = re.compile(r"""https?://[^\s<>"'，；。！？、（）【】]+""", re.IGNORECASE)
SENSITIVE_URL_TOKEN_KEYS = frozenset({"token", "auth", "sig", "key", "cookie", "jwt", "session"})
_SENSITIVE_PARAM_WORDS = frozenset({
    "token", "auth", "authorization", "oauth", "sig", "signature",
    "key", "apikey", "cookie", "cookies", "jwt", "session", "sessionid", "sessid", "phpsessid",
})
_REDACTED_TAG = "[redacted]"
_ANY_URL_RE = re.compile(r"""[a-zA-Z][a-zA-Z0-9+.-]*://[^\s<>"'`，；。！？、（）【】]+""")
_CAMEL_BOUNDARY_RE = re.compile(r"([a-z0-9])([A-Z])")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_AUTH_HEADER_RE = re.compile(
    r"""(?i)\b(Authorization|Proxy-Authorization)\s*:\s*(?:(Bearer|Basic|Digest|Token)\s+)?([^\s,;'"\r\n]+)"""
)
_COOKIE_HEADER_RE = re.compile(r"""(?i)\b(Cookie|Set-Cookie)\s*:\s*([^\r\n]+)""")
_INLINE_SENSITIVE_KV_RE = re.compile(
    r"""(?<![A-Za-z0-9_])((?:[A-Za-z0-9_-]*[_-])?(?:token|auth|authorization|sig|signature|key|cookie|cookies|jwt|session|sessionid|sessid|apikey)(?:[_-](?:id|key|token|value|secret))?)\s*=\s*([^\s&;,"'<>()\[\]{}，；。！？、（）【】]+)""",
    re.IGNORECASE,
)
_CAMEL_SENSITIVE_KV_RE = re.compile(
    r"""(?<![A-Za-z0-9_])([a-z][a-z0-9]*(?:Token|Auth|Sig|Signature|Key|Cookie|Jwt|JWT|Session)(?:Id|Key|Token|Value|Secret)?)\s*=\s*([^\s&;,"'<>()\[\]{}，；。！？、（）【】]+)"""
)
_BARE_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")


def _is_sensitive_param(name: str) -> bool:
    if not name:
        return False
    from urllib.parse import unquote

    decoded = unquote(name).strip()
    if not decoded:
        return False
    split = _CAMEL_BOUNDARY_RE.sub(r"\1_\2", decoded).lower()
    words = [w for w in _NON_ALNUM_RE.split(split) if w]
    if any(w in _SENSITIVE_PARAM_WORDS for w in words):
        return True
    return "".join(words) in _SENSITIVE_PARAM_WORDS


def _redact_kv_segment(segment: str) -> str:
    if not segment or "=" not in segment:
        return segment
    out = []
    for part in segment.split("&"):
        if "=" in part:
            k, v = part.split("=", 1)
            if _is_sensitive_param(k) and v:
                out.append(f"{k}={_REDACTED_TAG}")
                continue
        out.append(part)
    return "&".join(out)


def _split_url_trailing_punct(raw: str) -> tuple[str, str]:
    tail = ""
    s = raw
    while s:
        ch = s[-1]
        if ch in ".,;:":
            tail = ch + tail
            s = s[:-1]
        elif ch == ")" and s.count(")") > s.count("("):
            tail = ch + tail
            s = s[:-1]
        elif ch == "]" and s.count("]") > s.count("["):
            tail = ch + tail
            s = s[:-1]
        elif ch == "}" and s.count("}") > s.count("{"):
            tail = ch + tail
            s = s[:-1]
        else:
            break
    return s, tail


def redact_sensitive_url(url: str) -> str:
    """Redact proxy/URL userinfo credentials and sensitive query/fragment tokens without mutating safe URLs."""
    if not isinstance(url, str) or not url or "://" not in url:
        return url
    core, tail = _split_url_trailing_punct(url)
    scheme_sep = core.find("://")
    if scheme_sep <= 0:
        return url
    scheme = core[:scheme_sep]
    rest = core[scheme_sep + 3:]
    slash_idx = rest.find("/")
    head = rest if slash_idx < 0 else rest[:slash_idx]
    if "@" in head and ("?" not in head or head.rfind("@") < head.find("?")):
        at_pos = head.rfind("@")
        after_at = rest[at_pos + 1:]
        auth_tail_end = len(after_at)
        for sep in ("/", "?", "#"):
            idx = after_at.find(sep)
            if 0 <= idx < auth_tail_end:
                auth_tail_end = idx
        authority = f"{_REDACTED_TAG}@{after_at[:auth_tail_end]}"
        suffix = after_at[auth_tail_end:]
    else:
        auth_end = len(rest)
        for sep in ("/", "?", "#"):
            idx = rest.find(sep)
            if 0 <= idx < auth_end:
                auth_end = idx
        authority = rest[:auth_end]
        suffix = rest[auth_end:]
        if "@" in authority:
            _userinfo, hostport = authority.rsplit("@", 1)
            authority = f"{_REDACTED_TAG}@{hostport}"
    frag = ""
    if "#" in suffix:
        suffix, frag = suffix.split("#", 1)
        frag = "#" + _redact_kv_segment(frag)
    query = ""
    if "?" in suffix:
        suffix, query = suffix.split("?", 1)
        query = "?" + _redact_kv_segment(query)
    return f"{scheme}://{authority}{suffix}{query}{frag}{tail}"


def redact_sensitive_text(text: str) -> str:
    """Redact proxy credentials, sensitive URL tokens, auth/cookie headers, and bare JWTs in logs/errors."""
    if not isinstance(text, str) or not text:
        return text
    out = _ANY_URL_RE.sub(lambda match: redact_sensitive_url(match.group(0)), text)
    out = _AUTH_HEADER_RE.sub(
        lambda match: (
            f"{match.group(1)}: {match.group(2)} {_REDACTED_TAG}"
            if match.group(2)
            else f"{match.group(1)}: {_REDACTED_TAG}"
        ),
        out,
    )
    out = _COOKIE_HEADER_RE.sub(lambda match: f"{match.group(1)}: {_REDACTED_TAG}", out)
    out = _INLINE_SENSITIVE_KV_RE.sub(lambda match: f"{match.group(1)}={_REDACTED_TAG}", out)
    out = _CAMEL_SENSITIVE_KV_RE.sub(lambda match: f"{match.group(1)}={_REDACTED_TAG}", out)
    out = _BARE_JWT_RE.sub(_REDACTED_TAG, out)
    return out


def _diagnostic_url(spec: TaskSpec) -> str:
    """Keep captured-media signatures, proxy credentials, and sensitive tokens out of diagnostics."""
    if getattr(spec.options, "media", None):
        from .media_discovery import redact_url

        return redact_url(spec.url)
    return redact_sensitive_url(spec.url)


def _diagnostic_message(spec: TaskSpec, message):
    """Redact captured-media URLs plus proxy credentials and sensitive URL tokens in diagnostic text."""
    if not isinstance(message, str):
        return message
    if getattr(spec.options, "media", None):
        from .media_discovery import redact_url

        if isinstance(spec.url, str) and spec.url:
            message = message.replace(spec.url, redact_url(spec.url))
        message = _MEDIA_LOG_URL.sub(lambda match: redact_url(match.group(0)), message)
    return redact_sensitive_text(message)


def _write_log(st: TaskState) -> None:
    """One text file per finished task, for troubleshooting. OSErrors are isolated from the task FSM."""
    try:
        day = time.strftime("%Y-%m-%d", time.localtime(st.ended or time.time()))
        folder = logs_dir() / day
        if getattr(st.spec.options, "media", None):
            ident = "media"  # paths and router identifiers can themselves contain a signature
        else:
            r = classify(st.spec.url)
            ident = "".join(ch for ch in (r.ident or "")[:40] if ch.isalnum() or ch in "._-@") or "task"
        stamp = time.strftime('%H%M%S', time.localtime(st.ended or time.time()))
        name = f"{stamp}_{st.spec.platform}_{ident}_{st.id}.log"
        lines = [f"链接: {_diagnostic_url(st.spec)}",
                 f"状态: {STATUS_LABELS.get(st.status, st.status)}  {_diagnostic_message(st.spec, st.message)}",
                 f"文件: 新下载 {st.ok} / 已存在 {st.skip} / 失败 {st.fail}   流量 {st.bytes_done / 1048576:.1f} MB",
                 f"目录: {redact_sensitive_text(st.folder)}", f"用时: {max(0.0, st.ended - st.started):.0f} 秒", ""]
        lines += [f"{ts} [{lvl}] {_diagnostic_message(st.spec, msg)}" for ts, lvl, msg in st.logs]
        payload = "\n".join(lines)
        try:
            folder.mkdir(parents=True, exist_ok=True)
            (folder / name).write_text(payload, "utf-8", errors="replace")
        except OSError as exc:
            _log.warning("写入任务日志失败（已忽略，不影响任务状态）：%s (%s)", name, redact_sensitive_text(str(exc)))
    except Exception as exc:  # noqa: BLE001 - logging must never break a task
        try:
            _log.warning("生成任务日志失败（已忽略，不影响任务状态）：%s", redact_sensitive_text(str(exc)))
        except Exception:  # noqa: BLE001
            pass


def prune_logs(days: int = 14) -> int:
    """Delete per-task log folders older than ``days``; returns how many went.  v0.17: each folder on its own - one
    that cannot be removed (a file held open) is logged once and the others still go."""
    gone = 0
    try:
        cutoff = time.time() - days * 86400
        folders = list(logs_dir().iterdir())
    except Exception as e:  # noqa: BLE001
        _log.warning("清理旧日志：读不到日志文件夹（%s）", e)
        return 0
    for d in folders:
        try:
            if d.is_dir() and d.stat().st_mtime < cutoff:
                for f in d.iterdir():
                    f.unlink(missing_ok=True)
                d.rmdir()
                gone += 1
        except Exception as e:  # noqa: BLE001
            _log.warning("清理旧日志：%s 没能删除（%s）", d.name, e)
    return gone


def prune_logs_async(days: int = 14) -> threading.Thread:
    """v0.17: ``prune_logs`` on a daemon thread, so a start-up with thousands of old log files does not wait for
    it.  Returns the started thread (tests join it; the app lets it run)."""
    t = threading.Thread(target=prune_logs, args=(days,), name="og-prune-logs", daemon=True)
    t.start()
    return t
