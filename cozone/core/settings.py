"""Persistent user settings (%APPDATA%\\COZONE\\settings.json).

v0.14 (contract C4): YouTube is one of ``PLATFORMS`` (the 并发 / 网络 / 画质 tables) but has no login
(``LOGIN_PLATFORMS``: 登录管理, Cookie 状态, the Cookie table, the first-login gate; ``cookie_spec`` is always None).
BT is no web platform: not in ``PLATFORMS``, its own ``bt_*`` keys, ``limits['bt']`` (同时下载的种子数), always direct
(``proxy_for('bt')`` is None).  A BT task carries its copy of the BT settings in ``TaskOptions.bt`` and keeps the save
root it started with (:func:`refresh_bt_spec`); a YouTube task carries ``TaskOptions.yt`` (:meth:`Settings.yt_options`).

v0.44: ``bt_enabled`` / ``bt_extra_trackers`` are the built-in BT revival keys (the single-point gate
``core/bt_policy.py`` reads ``bt_enabled`` lazily; the generic load coercion checks both like every other bool).

v0.17 (contract C6): :func:`atomic_write_text` is ``core.durable``'s (flush + fsync before the replace);
``Settings.load`` reads through ``durable.read_json``: a damaged settings.json is set aside and its backup
(settings.json.bak) is used, a file another program holds is never taken for a damaged one
(``Settings.load_recovered`` / ``Settings.read_only``).
"""
from __future__ import annotations

import copy
import json
import logging
import math
import os
import re
import sys
import threading
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import TYPE_CHECKING, Optional
from urllib.parse import urlsplit

from . import durable as _durable
from . import platforms as _registry
from .models import BT_KEPT, LIBRARY_PLATFORMS, LONG_PLATFORMS, TaskOptions

if TYPE_CHECKING:
    from .models import TaskSpec

_log = logging.getLogger("cozone.settings")
_SETTINGS_SAVE_LOCK = threading.RLock()

# (v0.16 C1: both from the platform registry, same contents and order)
PLATFORMS = list(_registry.keys(web=True))
# v0.14: the platforms with a login (登录管理 / Cookie 状态 / the Cookie table of 设置 / the first-login gate / the
# tray's verification notices): YouTube is used anonymously only
LOGIN_PLATFORMS = list(_registry.keys(login=True))

# Meta / X rate-limit hard; Chinese platforms tolerate more parallelism -- except 小红书, whose risk control
# answers bursts of page requests with a captcha (461): one task at a time, 3 s between its page requests.
# v0.14: YouTube one task at a time as well (one IP); bt = 同时下载的种子数 (BT slots are outside max_tasks)
DEFAULT_LIMITS = {"instagram": 1, "x": 2, "threads": 2, "weibo": 3, "bilibili": 3, "douyin": 3, "tiktok": 2,
                  "xiaohongshu": 1, "youtube": 1, "bt": 2}
DEFAULT_SLEEP = {"instagram": 3.0, "x": 1.0, "threads": 2.0, "weibo": 1.0, "bilibili": 1.0, "douyin": 1.0,
                 "tiktok": 1.0, "xiaohongshu": 3.0, "youtube": 1.0}

# v0.14 BT / YouTube settings (contract C4): the rules Settings.load checks the new top-level keys with (a bad value
# -> its default and a load_errors note) and the copies a task gets (TaskOptions.bt / .yt)
BT_ENCRYPTIONS = ("enabled", "forced", "disabled")     # 允许加密 / 强制加密 / 不加密
BT_KB_MAX = 2_000_000                                  # KB/s (libtorrent takes its limits as an int of bytes / s)
BT_PORT_MAX = 65535
BT_CONNECTIONS_MIN, BT_CONNECTIONS_MAX = 10, 5000
BT_MINUTES_MAX = 1440                                  # bt_meta_minutes / bt_stall_minutes: one day at most
YT_CODECS = ("compat", "best")                         # 兼容优先 / 画质优先
YT_PACES = ("safe", "fast")
# seconds between the videos of a YouTube listing run (channel / playlist / 订阅更新; a pasted video starts at once):
# safe = a random wait in this range (yt-dlp's ``-t sleep`` preset), fast = 3 s
YT_PACE_WAIT = {"safe": (10.0, 20.0), "fast": (3.0, 3.0)}
_V014_RANGES = {"bt_down_kb": (0, BT_KB_MAX), "bt_up_kb": (0, BT_KB_MAX), "bt_port": (0, BT_PORT_MAX),
                "bt_connections": (BT_CONNECTIONS_MIN, BT_CONNECTIONS_MAX), "bt_meta_minutes": (1, BT_MINUTES_MAX),
                "bt_stall_minutes": (0, BT_MINUTES_MAX), "bt_notice_ack": (0, 1_000_000)}
_V014_CHOICES = {"bt_encryption": BT_ENCRYPTIONS, "yt_codec": YT_CODECS, "yt_pace": YT_PACES}
# v0.16 (contract C12): the new keys' rules (Settings.load: a bad value -> its default and a load_errors note).  v0.15
# ignores them and drops them when it saves (the README's 「回退到 v0.15 时」)
MY_PLATFORMS_AUTO = "auto"                             # 我使用的平台: 'auto' or a list of platform keys
HEALTH_PROBE_SCOPES = ("mine", "all", "off")           # 每日平台探测: 仅我用的平台 / 全部 / 关闭
IG_PACING_MODES = ("on", "after_block", "off")         # Instagram 节奏: 开 / 跳回首页后开 after_block_h 小时 / 关
DEFAULT_IG_PACING = {"mode": "on", "rest_s": [30, 90], "session_h": 3, "session_rest_min": 20, "after_block_h": 24}
# per platform ('*' = every other one): seconds between two bulk rows' starts (a random wait in the range) and rows
# per day (0 = no cap).  YouTube's range is YT_PACE_WAIT['safe'] (a single video skips that wait otherwise)
DEFAULT_BULK_PACING = {"instagram": {"gap_s": [20, 40], "daily_cap": 300},
                       "youtube": {"gap_s": [10, 20], "daily_cap": 0},
                       "*": {"gap_s": [0, 2], "daily_cap": 0}}


def _add_new_platforms() -> None:
    """v0.17 (contract C3): the platforms added since v0.16 take their defaults from their registry entries -
    ``limit`` (DEFAULT_LIMITS), ``sleep`` (DEFAULT_SLEEP, web platforms) and ``bulk`` (DEFAULT_BULK_PACING; None = the
    '*' row) - after the entries of the 10 older platforms, whose literals above stay as they are."""
    for p in _registry.REGISTRY:
        if p.since < 17:
            continue
        DEFAULT_LIMITS[p.key] = int(p.limit)
        if p.web:
            DEFAULT_SLEEP[p.key] = float(p.sleep)
        if p.bulk is not None:
            lo, hi, cap = p.bulk
            DEFAULT_BULK_PACING[p.key] = {"gap_s": [lo, hi], "daily_cap": int(cap)}


_add_new_platforms()
DEFAULT_BULK_BREAKER = 5                               # final refusals in a row that hold a batch's platform (0 = off)
PAUSE_REASONS = ("user", "soft_block")                 # Scheduler.pause_platform(reason=...)
_IG_PACING_RANGES = {"session_h": (0, 24), "session_rest_min": (0, 240), "after_block_h": (0, 168)}
_GAP_MAX = 3600                                        # seconds: a longer wait is a typo
_DAILY_CAP_MAX = 1_000_000
_BREAKER_MAX = 1000
# TaskOptions.bt key -> the setting it copies (models.BT_LIMIT_KEYS, in that order)
BT_SETTING_OF = {"down_kb": "bt_down_kb", "up_kb": "bt_up_kb", "port": "bt_port", "upnp": "bt_upnp", "dht": "bt_dht",
                 "pex": "bt_pex", "lsd": "bt_lsd", "encryption": "bt_encryption", "connections": "bt_connections",
                 "meta_minutes": "bt_meta_minutes", "stall_minutes": "bt_stall_minutes", "keep_awake": "bt_keep_awake"}

# Per-platform proxy policy (v0.7): "global" = today's behaviour (手填代理 > 系统代理 > 直连, see
# ``Settings.effective_proxy``), "direct" = never a proxy even when a system proxy is on (国内平台),
# "custom" = the URL in ``Settings.proxy_custom[platform]`` (e.g. a second node for one platform).
PROXY_POLICIES = ("global", "direct", "custom")
PROXY_POLICY_LABELS = {"global": "跟随全局", "direct": "直连", "custom": "自定义"}
PROXY_SCHEMES = ("http", "https", "socks5", "socks5h")

# Video quality cap (v0.8): per platform the highest video height to download (0 = 原画 / best available);
# the engines pick the best stream whose height is <= the cap (TaskOptions.max_height).  max_file_mb is one
# global size cap (0 = unlimited): a media file known to be larger is skipped (TaskOptions.max_file_mb).
QUALITY_HEIGHTS = (0, 2160, 1440, 1080, 720, 480, 360)
MAX_FILE_MB_LIMIT = 1_000_000                         # 1 TB: anything above is a typo, not a cap
# v0.12 保留空间: no new download starts while the download drive has less free space than this (GB; 0 = no check)
DEFAULT_MIN_FREE_GB = 2.0
# v0.17 (C6): what Settings.save() raises with while settings.json is held by another program (Settings.read_only);
# the notice of that state says the same
# v0.17: every save keeps the version it replaces as settings.json.bak (0 = every time)
SETTINGS_KEEP_BAK = 0
SETTINGS_LOCKED = "设置文件被占用，本次改动不会保存，关闭占用程序后重启应用"
MOTION_MODES = ("system", "full", "fluid", "snappy", "reduced")


def motion_feel_for(mode: object) -> str:
    """Map any persisted ``motion_mode`` value (including legacy ``'full'`` / ``'system'``) to Studio's 3-way feel."""
    norm = str(mode or "system").strip().lower()
    if norm == "reduced":
        return "reduced"
    if norm == "snappy":
        return "snappy"
    return "fluid"


def quality_label(height: object) -> str:
    """'原画' for 0, '720p' for 720 …; '' for None (= follow the global setting)."""
    if height is None:
        return ""
    try:
        h = int(height)
    except (TypeError, ValueError):
        return ""
    return "原画" if h <= 0 else f"{h}p"


def valid_height(v: object) -> Optional[int]:
    """``v`` as one of :data:`QUALITY_HEIGHTS` (ints, integral floats and digit strings accepted), else None."""
    if isinstance(v, bool):
        return None
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    elif isinstance(v, str) and v.strip().lstrip("-").isdigit():
        v = int(v.strip())
    return v if isinstance(v, int) and v in QUALITY_HEIGHTS else None
# host name / IPv4: letters, digits, '.', '-', '_' with an alphanumeric at both ends; IPv6 literal: hex + ':'
_HOST_RE = re.compile(r"[a-z0-9]([a-z0-9._\-]*[a-z0-9])?")
_IPV6_RE = re.compile(r"[0-9a-f:.]*:[0-9a-f:.]*")


def normalize_proxy_url(url: object) -> Optional[str]:
    """``url`` stripped when it is a usable proxy address (``http(s)://`` or ``socks5(h)://`` with a real
    host name / IP, optional ``user:pass@`` and a port in 1..65535), else None.  Shared by the settings
    validation and the dialog, so an unusable address is rejected while it is typed instead of failing
    every task at run time (``http://host:0``, ``http://-``, ``http://host:1080#``, ``http://user@host``)."""
    if not isinstance(url, str):
        return None
    u = url.strip()
    if not u or any(ch.isspace() for ch in u) or "#" in u:
        return None
    try:
        parts = urlsplit(u)
    except ValueError:
        return None
    host = parts.hostname
    if parts.scheme.lower() not in PROXY_SCHEMES or not host:
        return None
    if not (_HOST_RE.fullmatch(host) or _IPV6_RE.fullmatch(host)):
        return None
    try:
        port = parts.port                   # raises ValueError on "host:abc" / ports above 65535
    except ValueError:
        return None
    if port is not None and not 1 <= port <= 65535:
        return None
    if parts.username is not None and parts.password is None:
        return None                         # "user@host" without a password is a typo, not credentials
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        return None
    return u


def _user_home() -> Path:
    home = Path.home()
    if os.name == "nt" and sys.platform == "darwin":
        env_home = os.environ.get("HOME", "").strip()
        env_up = os.environ.get("USERPROFILE", "").strip()
        if env_home and env_up and home == Path(env_up) and env_home != env_up:
            return Path(env_home)
    return home


def default_download_dir() -> Path:
    """Default download folder (``~/Downloads/COZONE`` on macOS and Windows)."""
    from .legacy_names import PRODUCT_NAME

    base = _user_home() if sys.platform == "darwin" else Path.home()
    return base / "Downloads" / PRODUCT_NAME


def cache_dir() -> Path:
    """Per-user COZONE cache root, honoring ``LOCALAPPDATA`` overrides first."""
    from .legacy_names import PRODUCT_NAME

    local = os.environ.get("LOCALAPPDATA", "").strip()
    if local:
        return Path(local).absolute() / PRODUCT_NAME
    if sys.platform == "darwin":
        return _user_home() / "Library" / "Caches" / PRODUCT_NAME
    return Path.home() / "AppData" / "Local" / PRODUCT_NAME


def app_dir() -> Path:
    from .legacy_names import profile_directory

    p = profile_directory()
    p.mkdir(parents=True, exist_ok=True)
    return p


def cookies_dir() -> Path:
    p = app_dir() / "cookies"
    p.mkdir(parents=True, exist_ok=True)
    return p


def login_cookie_file(platform: str) -> Path:
    return cookies_dir() / f"{platform}.txt"


def logs_dir() -> Path:
    p = app_dir() / "logs"
    p.mkdir(parents=True, exist_ok=True)
    return p


def tasks_file() -> Path:
    return app_dir() / "tasks.json"


def scheduler_state_file() -> Path:
    """v0.11: what the queue was waiting for at exit (platform cooldowns, throttle, 暂停队列); read once by the next
    start (an upgrade that takes over keeps them), see ``Scheduler.export_waits``."""
    return app_dir() / "scheduler_state.json"


def subscriptions_file() -> Path:
    return app_dir() / "subscriptions.json"


def extractors_dir() -> Path:
    """Where updated gallery-dl / yt-dlp packages are unpacked (see core/updater.py)."""
    p = app_dir() / "extractors"
    p.mkdir(parents=True, exist_ok=True)
    return p


def atomic_write_text(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` via a sibling temp file + ``os.replace`` so a crash / power loss
    mid-write leaves either the old or the new file, never a truncated one.  Raises OSError on failure
    (the temp file is removed first).  v0.17: ``durable.atomic_write_text`` does it - the temp file is fsync'ed
    before the replace, has a name of its own per writer, and the replace is tried again briefly while another
    program holds the file; no backup is kept (a caller that wants one calls durable itself)."""
    _durable.atomic_write_text(path, text)


def _coerce(default, v) -> tuple:
    """(value, ok): ``v`` converted to the type of ``default`` (bool / int / float / str / dict);
    ``ok`` is False when that is impossible and the default is returned instead."""
    if isinstance(default, bool):
        if isinstance(v, bool):
            return v, True
        if isinstance(v, (int, float)) and v in (0, 1):
            return bool(v), True
        if isinstance(v, str) and v.strip().lower() in ("true", "false", "1", "0", "yes", "no"):
            return v.strip().lower() in ("true", "1", "yes"), True
        return default, False
    if isinstance(default, int):
        if isinstance(v, bool):
            return default, False
        if isinstance(v, int):
            return v, True
        if isinstance(v, float) and v.is_integer():
            return int(v), True
        if isinstance(v, str):
            try:
                return int(v.strip()), True
            except ValueError:
                return default, False
        return default, False
    if isinstance(default, float):
        if isinstance(v, bool):
            return default, False
        if isinstance(v, (int, float)):
            return float(v), True
        if isinstance(v, str):
            try:
                return float(v.strip()), True
            except ValueError:
                return default, False
        return default, False
    if isinstance(default, str):
        return (v, True) if isinstance(v, str) else (default, False)
    if isinstance(default, dict):
        return (dict(v), True) if isinstance(v, dict) else (default, False)
    return v, True


@dataclass
class CookieChoice:
    # "auto": use the login-helper cookies if saved, else none
    # "none": never send cookies
    # "file": a user-chosen cookies.txt
    # "browser": read from an installed browser (firefox works best on Windows)
    mode: str = "auto"
    file: str = ""
    browser: str = "firefox"


COOKIE_MODES = ("auto", "none", "file", "browser")


def cookie_choice(d: object) -> CookieChoice:
    """A :class:`CookieChoice` from whatever ``Settings.cookies[platform]`` holds: unknown keys are ignored,
    non-string values and unknown modes fall back to the defaults.  Never raises (``CookieChoice(**d)``
    would on a hand-edited settings.json with an extra key)."""
    c = CookieChoice()
    if isinstance(d, dict):
        for f in fields(CookieChoice):
            v = d.get(f.name, f.default)
            if isinstance(v, str):
                setattr(c, f.name, v)
        if c.mode not in COOKIE_MODES:
            c.mode = "auto"
    return c


@dataclass
class Settings:
    out_dir: str = field(default_factory=lambda: str(default_download_dir()))
    max_tasks: int = 6                                   # global concurrent tasks
    limits: dict = field(default_factory=lambda: dict(DEFAULT_LIMITS))
    sleep: dict = field(default_factory=lambda: dict(DEFAULT_SLEEP))
    file_workers: int = 4                                # parallel files inside one task
    proxy: str = ""                                      # "" = none / system
    use_system_proxy: bool = True
    # per platform: "global" | "direct" | "custom" (see PROXY_POLICIES) and the URL used by "custom"
    proxy_policy: dict = field(default_factory=lambda: {p: "global" for p in PLATFORMS})
    proxy_custom: dict = field(default_factory=lambda: {p: "" for p in PLATFORMS})
    # (v0.14: an entry for youtube too, so code that walks PLATFORMS never misses one; cookie_spec ignores it)
    cookies: dict = field(default_factory=lambda: {p: asdict(CookieChoice()) for p in PLATFORMS})
    default_max_items: int = 0                           # 0 = all
    images: bool = True
    videos: bool = True
    watch_clipboard: bool = False
    theme: str = "system"                                # system | light | dark
    incremental: bool = True                             # "只补新内容" checkbox state
    stop_on_existing: int = 10                           # consecutive existing posts before a profile task stops
    auto_retry: int = 1                                  # automatic retries of failed (non-login) tasks
    restore_tasks: bool = True                           # keep the task list across restarts
    captions: bool = False                               # save <post>.txt with title / caption / link
    check_updates: bool = True                           # check PyPI for newer gallery-dl / yt-dlp at startup
    chunks_per_file: int = 4                             # parallel range-chunks per large file (B站 etc.)
    sub_auto_hours: int = 0                              # auto "订阅更新" every N hours (0 = off)
    sub_last_auto_run: float = 0.0                       # Unix time of the last automatic subscription update
    minimize_to_tray: bool = False                       # closing the window hides it to the system tray
    tray_notify: bool = True                             # tray balloon when an automatic update finishes
    # ---- unattended operation
    autostart: bool = False                              # start with Windows, hidden in the tray (core/autostart.py)
    window_enabled: bool = False                         # only start new tasks inside [window_start, window_end)
    window_start: str = "02:00"                          # "HH:MM"; the range may cross midnight (23:00 -> 06:00)
    window_end: str = "07:00"
    global_download_kb: int = 0                          # total managed media KiB/s; 0 unlimited
    fair_platform_start: bool = False
    yield_long_waits: bool = False
    speed_limit_kb: int = 0                              # per-task download speed limit in KB/s (0 = unlimited)
    health_probe: bool = True                            # daily dry-run probe of every platform (core/health.py)
    # ---- task archiving (the main window moves old finished tasks out of the live list)
    archive_days: int = 30                               # finished tasks older than N days are archived (0 = never)
    archive_keep: int = 2000                             # at most N finished tasks are kept in the archive
    # ---- quality / size caps (v0.8; TaskOptions.max_height / max_file_mb)
    quality_cap: dict = field(default_factory=lambda: {p: 0 for p in PLATFORMS})   # height per platform, 0 = 原画
    max_file_mb: int = 0                                 # skip a media file larger than N MB (0 = unlimited)
    # ---- v0.12 本机问题: free space (GB) to keep on the download drive (0 = no check); see reserve_gb()
    min_free_gb: float = DEFAULT_MIN_FREE_GB
    # ---- v0.14 BT (contract C4; each checked by load: _V014_RANGES / _V014_CHOICES / bt_dir_problem)
    bt_dir: str = ""                                     # '' = <out_dir>\bt (see bt_root())
    bt_down_kb: int = 0                                  # download limit per torrent, KB/s (0 = unlimited)
    bt_up_kb: int = 1024                                 # upload limit per torrent while downloading (KB/s, payload)
    bt_port: int = 0                                     # listen port (0 = a random one per session)
    bt_upnp: bool = False                                # UPnP / NAT-PMP port mapping
    bt_dht: bool = True
    bt_pex: bool = True
    bt_lsd: bool = True                                  # 本地发现
    bt_encryption: str = "enabled"                       # BT_ENCRYPTIONS
    bt_connections: int = 500                            # connections per torrent
    bt_meta_minutes: int = 30                            # a magnet without its metadata after N minutes fails
    bt_stall_minutes: int = 60                           # a torrent without new data for N minutes fails (0 = waits)
    bt_pick_files: bool = True                           # a multi-file .torrent asks which files before it is added
    bt_keep_awake: bool = True                           # no idle sleep while a torrent downloads
    bt_notice_ack: int = 0                               # the version of 「BT / 磁力下载须知」 confirmed (0 = none)
    # ---- v0.14 YouTube
    yt_codec: str = "compat"                             # YT_CODECS: 兼容优先 / 画质优先
    yt_pace: str = "safe"                                # YT_PACES: the wait between a listing run's videos
    # ---- v0.16 (contract C12; each checked by load, see the constants above)
    my_platforms: object = MY_PLATFORMS_AUTO             # 'auto' | [platform, ...] (core/platforms.visible)
    health_probe_scope: str = "mine"                     # HEALTH_PROBE_SCOPES; health_probe follows it (off -> False)
    paused_platforms: dict = field(default_factory=dict)  # {platform: {"reason", "since"}} (Scheduler.paused_platforms)
    ig_pacing: dict = field(default_factory=lambda: copy.deepcopy(DEFAULT_IG_PACING))
    bulk_pacing: dict = field(default_factory=lambda: copy.deepcopy(DEFAULT_BULK_PACING))
    bulk_breaker: int = DEFAULT_BULK_BREAKER
    bulk_resume_on_start: bool = False                   # unfinished batches go on at a normal start (default: held)
    auto_update_kernel: bool = True                      # 平台连续失败时自动更新内核 (missing: check_updates' value)
    last_seen_version: str = ""                          # the version that ran last (a one-time note after an upgrade)
    onboarding_state: str = ""                           # '' = legacy/unset; pending/done = local first-use help only
    # v0.44: the built-in BT revival gate (core/bt_policy.py). Declared BEFORE the
    # v0.27 block: the v0.27 option fields must stay the positional tail of the
    # dataclass and of every persisted document (tests/tools/v027_settings_rules).
    bt_enabled: bool = True                              # 内置 BT 总开关（关 = 历史退役行为：拒绝 BT / 磁力）
    bt_extra_trackers: bool = True                       # 添加种子时追加公共 tracker（去重；关 = 只用种子自带来源）
    # v0.62: Studio UI 2.0 appearance preferences (before the v0.27 positional tail)
    ui_accent: str = "cobalt"                            # cobalt | emerald | amber | violet | coral | teal
    ui_density: str = "comfortable"                      # compact | comfortable | relaxed
    ui_scale: int = 100                                  # 90 | 100 | 110 | 120 (%)
    # v0.27: appended to retain the positional layout of all older settings fields.
    audios: bool = True
    documents: bool = True
    motion_mode: str = "system"                          # system | full | fluid | snappy | reduced
    animation_fps: int = 0                               # 0 follows the screen; 60 is the power-saving ceiling
    notified_v027: bool = False                          # one-time v0.27 capability note; older notices are unchanged

    # plain class attribute, NOT a dataclass field (never saved): notes about values load() had to reset
    load_errors = ()
    # v0.17 (C6), never saved either: how load() got its values when not from an intact settings.json -
    # {"source": "bak" | "locked" | "none", "at": when the backup's content was written (None: no backup was used),
    #  "aside": the name the damaged file was set aside under ('' = nothing was moved)}; None = the file itself, or
    # no file yet.  The file-level story is told from here (gui.mw_selfcheck); load_errors keeps the values load()
    # corrected (and, for "none", v0.16's 「无法解析…已恢复全部默认值」 line)
    load_recovered = None

    def __post_init__(self):
        # (not a field: health_probe / health_probe_scope as last loaded or saved - save() tells which one changed)
        self._probe_pair = (self.health_probe, self.health_probe_scope)
        # v0.17 (C6), not a field: settings.json was held by another program when load() read it - this run never
        # writes it (save() raises OSError(SETTINGS_LOCKED))
        self.read_only = False
        self._reset_pending = False
        self._unpreserved_damage = False
        self.load_origin = "constructed"                 # runtime-only; never inferred from an empty task list
        self._committed_download_policy = self._policy_values(dict(
            global_download_kb=self.global_download_kb, fair_platform_start=self.fair_platform_start,
            yield_long_waits=self.yield_long_waits, max_tasks=self.max_tasks, limits=self.limits))

    @staticmethod
    def _policy_values(document) -> tuple:
        """Five confirmed scalar values; no live widget or mutable nested mapping survives."""
        cap, valid = _coerce(0, document.get("global_download_kb", 0))
        if not valid or not 0 <= cap <= BT_KB_MAX:
            raise OSError("全局媒体上限无效，设置未保存")
        limits = document.get("limits")
        limits = limits if isinstance(limits, dict) else {}
        bt_default = int(DEFAULT_LIMITS.get("bt", 2))
        return tuple(dict(global_download_kb=cap,
                          fair_platform_start=_coerce(False, document.get("fair_platform_start", False))[0],
                          yield_long_waits=_coerce(False, document.get("yield_long_waits", False))[0],
                          max_tasks=_coerce(6, document.get("max_tasks", 6))[0],
                          bt_slots=_coerce(bt_default, limits.get("bt", bt_default))[0]).items())  # v0.44: the real BT width again

    def download_policy(self) -> dict:
        """Read a published snapshot without filesystem access or waiting on a save."""
        return dict(self._committed_download_policy)

    # ------------------------------------------------------------------ io
    @classmethod
    def load(cls) -> "Settings":
        """Read settings.json; every value is coerced to the type of its default and falls back to the
        default (recorded in ``load_errors``) when that fails, so a hand-edited or half-written file
        can never crash the scheduler or the GUI.  An unparsable file is kept as settings.json.bad.

        v0.17 (C6, ``durable.read_json``): a damaged file is set aside (settings.json.bad, then .bad-<time>) and the
        values come from settings.json.bak when that is intact (``load_recovered`` source 'bak'), else they are the
        defaults ('none', with v0.16's ``load_errors`` line).  A file that cannot be opened - another program holds
        it - is never set aside, renamed or overwritten ('locked'): the values are the backup's (the defaults without
        one) and this object is ``read_only``."""
        f = app_dir() / "settings.json"
        s = cls()
        errors: list[str] = []
        defaults = cls()
        res = _durable.read_json(f, expect=dict)
        s.load_origin = res.source
        data: dict = res.data if isinstance(res.data, dict) else {}
        # A crash or failed save can leave only the .bad copy after read_json moved the original. Such a restart
        # is not a first installation: the default output directory still needs explicit confirmation.
        orphaned_damage = res.source == "missing" and any(f.parent.glob(f.name + ".bad*"))
        s._reset_pending = res.source == "none" or orphaned_damage or data.get("settings_reset_pending") is True
        if s._reset_pending and res.source in ("main", "missing"):
            s.load_recovered = {"source": "none", "at": None, "aside": ""}
        if res.source == "none":
            errors.append(f"settings.json 无法解析（{res.error.split(':', 1)[0]}），已恢复全部默认值")
        if res.source in ("bak", "locked", "none"):
            s.load_recovered = {"source": res.source, "at": res.bak_mtime,
                                "aside": res.set_aside.name if res.set_aside is not None else ""}
            s.read_only = res.source == "locked"
        s._unpreserved_damage = (res.source in ("bak", "none") and bool(res.error)
                                 and res.set_aside is None and f.exists())
        if s._unpreserved_damage:
            s.read_only = True
        for k, v in data.items():
            # (saved fields only: never a method or one of the attributes above that are not saved)
            if k not in cls.__dataclass_fields__ or k == "my_platforms":
                continue
            val, ok = _coerce(getattr(defaults, k), v)
            if not ok:
                errors.append(f"{k} = {_short(v)}（已恢复默认 {_short(getattr(defaults, k))}）")
            setattr(s, k, val)
        if s.onboarding_state not in ("", "pending", "done"):
            s.onboarding_state = ""
        motion_mode = s.motion_mode.strip().lower()
        if motion_mode not in MOTION_MODES:
            errors.append(f"motion_mode = {_short(s.motion_mode)}（已恢复默认 'system'）")
            motion_mode = "system"
        s.motion_mode = motion_mode
        if s.animation_fps not in (0, 60):
            errors.append(f"animation_fps = {_short(s.animation_fps)}（已恢复默认 0 = 跟随屏幕）")
            s.animation_fps = 0
        s.ui_accent = str(getattr(s, "ui_accent", "cobalt") or "cobalt").strip().lower()
        if s.ui_accent not in ("cobalt", "emerald", "amber", "violet", "coral", "teal"):
            s.ui_accent = "cobalt"
        s.ui_density = str(getattr(s, "ui_density", "comfortable") or "comfortable").strip().lower()
        if s.ui_density not in ("compact", "comfortable", "relaxed"):
            s.ui_density = "comfortable"
        if s.ui_scale not in (90, 100, 110, 120):
            s.ui_scale = 100
        if res.source == "missing" and not s._reset_pending:
            s.onboarding_state = "pending"
        for name, table, conv in (("limits", DEFAULT_LIMITS, int), ("sleep", DEFAULT_SLEEP, float)):
            d = getattr(s, name)
            for p, default in table.items():
                if p in d:
                    val, ok = _coerce(conv(default), d[p])
                    if not ok:
                        errors.append(f"{name}.{p} = {_short(d[p])}（已恢复默认 {default}）")
                    d[p] = val
                else:
                    d[p] = default              # fill new platforms / keys
        for p in PLATFORMS:
            c = s.cookies.get(p)
            if not isinstance(c, dict):
                if c is not None:
                    errors.append(f"cookies.{p} = {_short(c)}（已恢复默认）")
                s.cookies[p] = asdict(CookieChoice())
                continue
            # rebuild the entry from the known fields only: an extra / misspelt key or a non-string value in a
            # hand-edited file must never make cookie_spec() / cookie_status() raise later (S1)
            fixed = cookie_choice(c)
            for fld in fields(CookieChoice):
                if fld.name in c and not isinstance(c[fld.name], str):
                    errors.append(f"cookies.{p}.{fld.name} = {_short(c[fld.name])}（已恢复默认 {fld.default!r}）")
            if isinstance(c.get("mode"), str) and c["mode"] not in COOKIE_MODES:
                errors.append(f"cookies.{p}.mode = {_short(c['mode'])}（已恢复默认 'auto'）")
            unknown = sorted(k for k in c if k not in {fld.name for fld in fields(CookieChoice)})
            if unknown:
                errors.append(f"cookies.{p} 含未知字段 {', '.join(map(str, unknown))}（已忽略）")
            s.cookies[p] = asdict(fixed)
        # per-platform proxy policy: unknown policy -> global; custom URL kept as text (the dialog shows
        # it for correction) but an invalid one cannot be used, so the policy falls back to global
        for p in PLATFORMS:
            pol = s.proxy_policy.get(p, "global")
            if not isinstance(pol, str) or pol not in PROXY_POLICIES:
                if p in s.proxy_policy:
                    errors.append(f"proxy_policy.{p} = {_short(pol)}（已恢复默认 'global'）")
                pol = "global"
            url = s.proxy_custom.get(p, "")
            if not isinstance(url, str):
                errors.append(f"proxy_custom.{p} = {_short(url)}（已清空）")
                url = ""
            url = url.strip()
            if pol == "custom" and normalize_proxy_url(url) is None:
                errors.append(f"proxy_custom.{p} = {_short(url)} 不是有效的代理地址（{p} 已改为跟随全局）")
                pol = "global"
            s.proxy_policy[p], s.proxy_custom[p] = pol, url
        # the global proxy gets the same validation as the per-platform ones (the dialog refuses bad input
        # since v0.7.1, but an older or hand-edited settings.json may still hold junk)
        gp = (s.proxy or "").strip()
        if gp:
            norm = normalize_proxy_url(gp)
            if norm is None:
                errors.append(f"proxy = {_short(gp)} 不是有效的代理地址（已清空，改用系统代理 / 直连）")
                s.proxy = ""
            else:
                s.proxy = norm
        # quality cap per platform: one of QUALITY_HEIGHTS, anything else -> 0 (原画); missing platforms filled
        caps = s.quality_cap
        for p in PLATFORMS:
            if p not in caps:
                caps[p] = 0
                continue
            h = valid_height(caps[p])
            if h is None:
                errors.append(f"quality_cap.{p} = {_short(caps[p])}（已恢复默认 原画）")
                h = 0
            caps[p] = h
        if not 0 <= s.max_file_mb <= MAX_FILE_MB_LIMIT:
            errors.append(f"max_file_mb = {_short(s.max_file_mb)}（已恢复默认 0 = 不限）")
            s.max_file_mb = 0
        if not (math.isfinite(s.min_free_gb) and s.min_free_gb >= 0):          # negative / NaN / inf
            errors.append(f"min_free_gb = {_short(s.min_free_gb)}（已恢复默认 {DEFAULT_MIN_FREE_GB:g} GB）")
            s.min_free_gb = DEFAULT_MIN_FREE_GB
        # v0.14 BT / YouTube keys (a wrong type was reset above): ranges, choices, the BT folder rule
        for k in (*_V014_RANGES, *_V014_CHOICES):
            v = getattr(s, k)
            ok = _v014_value(k, v)
            if ok is None:
                errors.append(f"{k} = {_short(v)}（已恢复默认 {_short(getattr(defaults, k))}）")
                ok = getattr(defaults, k)
            setattr(s, k, ok)
        problem = bt_dir_problem(s.bt_dir, s.out_dir)
        if problem:
            errors.append(f"bt_dir = {_short(s.bt_dir)}（{problem}，已恢复默认：下载目录\\bt）")
            s.bt_dir = ""
        s.bt_dir = s.bt_dir.strip()
        if type(s.global_download_kb) is not int or not 0 <= s.global_download_kb <= BT_KB_MAX:
            errors.append("global_download_kb 无效（已恢复默认 0 = 不限）")
            s.global_download_kb = 0
        _load_v016(s, data, errors)
        s.load_errors = errors
        for e in errors:
            _log.warning("settings.json：%s", e)
        if res.source == "bak" and not s.read_only:
            s._write_back(f)
        if res.source == "locked":
            _log.warning("settings.json 被其他程序占用（%s）：本次只读，不会保存设置的改动", res.error)
        _log.info("设置已加载（%s；%d 处已修正）", (f if res.source == "main" else _durable.bak_path(f)) if data
                  else "默认值", len(errors))
        s._committed_download_policy = s._policy_values(s._document())
        return s

    def save(self) -> None:
        """Write settings.json (atomically, ``atomic_write_text``).  Raises OSError when it cannot be written - also,
        without touching the file, while this object is ``read_only`` (``SETTINGS_LOCKED``)."""
        with _SETTINGS_SAVE_LOCK:
            self._sync_probe()
            if self._unpreserved_damage:
                raise OSError("损坏的设置文件未能另存，本次保留原文件，释放文件后重启应用")
            if getattr(self, "read_only", False):
                raise OSError(SETTINGS_LOCKED)
            document = self._document()
            policy = self._policy_values(document)
            # Publish only after this exact document's atomic replacement succeeded.
            _durable.atomic_write_text(app_dir() / "settings.json", json.dumps(document, ensure_ascii=False, indent=2),
                                       keep_bak=SETTINGS_KEEP_BAK)
            self._committed_download_policy = policy

    def _document(self) -> dict:
        data = asdict(self)
        if self._reset_pending:
            data["settings_reset_pending"] = True
        return data

    def confirm_reset(self) -> None:
        """Explicit user save acknowledges reset defaults; automatic saves never remove the protection."""
        previous = self._reset_pending
        self._reset_pending = False
        try:
            self.save()
        except Exception:
            self._reset_pending = previous
            raise
        if previous and isinstance(self.load_recovered, dict) and self.load_recovered.get("source") == "none":
            self.load_recovered = None

    def _write_back(self, f: Path) -> None:
        """v0.17: values read from settings.json.bak go back into settings.json at once (the damaged file was set aside
        or the file was missing), so the next start reads the file itself again.  A failure is only logged: the next
        start finds the backup again."""
        try:
            _durable.atomic_write_text(f, json.dumps(self._document(), ensure_ascii=False, indent=2))
            _log.warning("settings.json 已用备份的内容写回")
        except OSError as e:
            _log.warning("settings.json 没能用备份的内容写回：%s", _durable.describe(e))

    def defaults_only(self) -> bool:
        """v0.17: nothing of settings.json could be used, so every value in memory is the default - the download dir
        too: the file was damaged and there was no usable backup (``load_recovered`` source 'none'), or another
        program held it and there was no backup to read instead ('locked' without a backup time).  The main window
        starts nothing by itself in such a run (a queue that ran on would download everything again into the default
        folder)."""
        if self._reset_pending:
            return True
        r = self.load_recovered
        if not isinstance(r, dict):
            return False
        return r.get("source") == "none" or (r.get("source") == "locked" and r.get("at") is None)

    def _sync_probe(self) -> None:
        """v0.16: ``health_probe`` follows ``health_probe_scope`` (off -> False), or the other way round when only
        ``health_probe`` changed since the last load / save (a dialog that knows only the old key); then both agree."""
        probe = bool(self.health_probe)
        scope = self.health_probe_scope
        if scope not in HEALTH_PROBE_SCOPES:
            scope = "mine" if probe else "off"
        last_probe, last_scope = getattr(self, "_probe_pair", (probe, scope))
        if scope == last_scope and probe != last_probe:
            scope = ("mine" if last_scope == "off" else last_scope) if probe else "off"
        self.health_probe, self.health_probe_scope = scope != "off", scope
        self._probe_pair = (self.health_probe, scope)

    # ------------------------------------------------------------------ v0.16 (contract C12)
    def probe_scope(self) -> str:
        """The daily probe's scope (HEALTH_PROBE_SCOPES): 'off' also when ``health_probe`` is off."""
        scope = self.health_probe_scope if self.health_probe_scope in HEALTH_PROBE_SCOPES else "mine"
        return scope if self.health_probe else "off"

    def ig_pacing_config(self) -> dict:
        """``ig_pacing`` with every key valid (DEFAULT_IG_PACING for a missing or bad one; set in code after load)."""
        return _v016_ig_pacing(self.ig_pacing if isinstance(self.ig_pacing, dict) else {}, [])

    def bulk_pacing_for(self, platform: str) -> dict:
        """``{"gap_s": (lo, hi), "daily_cap": n}`` of ``platform``'s bulk rows: its own ``bulk_pacing`` entry, else the
        '*' one (valid values only; daily_cap 0 = no cap)."""
        table = _v016_bulk_pacing(self.bulk_pacing if isinstance(self.bulk_pacing, dict) else {}, [])
        e = table.get(str(platform)) or table["*"]
        return {"gap_s": (e["gap_s"][0], e["gap_s"][1]), "daily_cap": int(e["daily_cap"])}

    # ------------------------------------------------------------------ helpers
    def cookie_choice(self, platform: str) -> CookieChoice:
        """The validated cookie choice of ``platform`` (see :func:`cookie_choice`; never raises)."""
        return cookie_choice(self.cookies.get(platform) if isinstance(self.cookies, dict) else None)

    def cookie_spec(self, platform: str) -> Optional[dict]:
        if platform not in LOGIN_PLATFORMS:
            return None                     # v0.14: YouTube is anonymous only, BT has no login
        c = self.cookie_choice(platform)
        if c.mode == "none":
            return None
        if c.mode == "file" and c.file and os.path.exists(c.file):
            return {"file": c.file}
        if c.mode == "browser" and c.browser:
            return {"browser": c.browser}
        if c.mode == "auto":
            f = login_cookie_file(platform)
            if f.exists() and f.stat().st_size > 0:
                return {"file": str(f)}
        return None

    def max_height_for(self, platform: str) -> int:
        """The video height cap of ``platform`` (0 = 原画); never raises on a hand-edited value."""
        caps = self.quality_cap if isinstance(self.quality_cap, dict) else {}
        return valid_height(caps.get(platform, 0)) or 0

    def file_size_cap(self) -> int:
        """``max_file_mb`` clamped to 0..MAX_FILE_MB_LIMIT (0 = unlimited)."""
        try:
            v = int(self.max_file_mb or 0)
        except (TypeError, ValueError):
            return 0
        return v if 0 <= v <= MAX_FILE_MB_LIMIT else 0

    def reserve_gb(self) -> float:
        """``min_free_gb`` as a usable number of GB (0 = no check); a value that is not one (set in code after
        ``load``) -> 0, never an error."""
        v = self.min_free_gb
        if isinstance(v, bool):
            return 0.0
        try:
            v = float(v or 0)
        except (TypeError, ValueError):
            return 0.0
        return v if math.isfinite(v) and v > 0 else 0.0

    def effective_proxy(self) -> Optional[str]:
        if self.proxy.strip():
            return self.proxy.strip()
        if self.use_system_proxy:
            return system_proxy()
        return None

    def proxy_for(self, platform: str) -> Optional[str]:
        """Proxy for a task of ``platform`` (None = direct) according to ``proxy_policy[platform]``:
        "direct" -> None even when a system proxy is on; "custom" -> the validated URL in
        ``proxy_custom[platform]``; "global" (default, unknown or an unusable custom URL) ->
        :meth:`effective_proxy`.  Task creation, refresh_spec and the health probe all go through this.
        v0.14: BT is always direct (None): never a typed, system or Clash proxy (an HTTP proxy cannot carry peers)."""
        if platform in LONG_PLATFORMS:
            return None
        policy = self.proxy_policy.get(platform, "global") if isinstance(self.proxy_policy, dict) else "global"
        if policy == "direct":
            return None
        if policy == "custom":
            raw = self.proxy_custom.get(platform, "") if isinstance(self.proxy_custom, dict) else ""
            url = normalize_proxy_url(raw)
            if url:
                return url
            # the fallback must not be silent: the platform's traffic goes through the global proxy now (SE2)
            key = (platform, str(raw))
            if key not in _custom_warned:
                _custom_warned.add(key)
                _log.warning("%s 的自定义代理地址无效（%s），已改为跟随全局代理", platform, _short(raw))
        return self.effective_proxy()

    def proxy_policy_text(self, platform: str) -> str:
        """'跟随全局' / '直连' / '自定义 http://…' for status displays."""
        policy = self.proxy_policy.get(platform, "global")
        if policy == "custom":
            return f"自定义 {self.proxy_custom.get(platform, '')}".strip()
        return PROXY_POLICY_LABELS.get(policy, PROXY_POLICY_LABELS["global"])

    # ------------------------------------------------------------------ v0.14 BT / YouTube (contract C4 / C5)
    def bt_root(self) -> str:
        """The folder new torrents are saved in: ``bt_dir`` when it is set and usable, else <下载目录>\\bt
        (``torrent_meta.bt_root``).  A torrent that started keeps the root it started with (:func:`refresh_bt_spec`)."""
        from .torrent_meta import bt_root

        d = self.bt_dir if isinstance(self.bt_dir, str) else ""
        return bt_root(self.out_dir, "" if bt_dir_problem(d, self.out_dir) else d)

    def bt_skip_dirs(self) -> list[str]:
        """The folders that hold BT downloads besides <下载目录>\\bt (which the library and 清理 skip by its name,
        whatever ``bt_dir`` says): the ``bt_dir`` setting and the save roots of the torrents that started
        (``torrent_meta.pinned_roots``), never the download dir or one of its platform folders.  For
        ``Library.scan(skip=...)``, ``userdata.restore_library(skip=...)`` and ``cleanup.scan(bt_dirs=...)``."""
        from .torrent_meta import pinned_roots

        out, seen = [], set()
        for d in [self.bt_dir if isinstance(self.bt_dir, str) else ""] + pinned_roots():
            d = d.strip()
            key = os.path.normcase(os.path.normpath(d)) if d else ""
            if key and key not in seen and not bt_dir_problem(d, self.out_dir):
                seen.add(key)
                out.append(d)
        return out

    def bt_limits(self) -> dict:
        """The BT settings a torrent runs with, as ``TaskOptions.bt`` keys (``models.BT_LIMIT_KEYS``); a value that is
        no valid setting (set in code after ``load``) gives its default."""
        defaults = Settings.__dataclass_fields__
        out = {}
        for key, name in BT_SETTING_OF.items():
            v = getattr(self, name, None)
            default = defaults[name].default
            if isinstance(default, bool):
                v = v if isinstance(v, bool) else default
            else:
                v = _v014_value(name, v)
                v = default if v is None else v
            out[key] = v
        return out

    def yt_options(self, old: Optional[dict] = None) -> dict:
        """``TaskOptions.yt`` of a YouTube task as configured now: ``codec`` (YT_CODECS) and ``pace`` (YT_PACES) over
        the other keys of ``old``."""
        d = copy.deepcopy(old) if isinstance(old, dict) else {}
        d["codec"] = _v014_value("yt_codec", self.yt_codec) or "compat"
        d["pace"] = _v014_value("yt_pace", self.yt_pace) or "safe"
        return d


def _v014_value(name: str, v):
    """``v`` as a valid value of the v0.14 setting ``name`` (a choice in lower case, a number in its range), None when
    it is none."""
    if name in _V014_CHOICES:
        s = v.strip().lower() if isinstance(v, str) else None
        return s if s in _V014_CHOICES[name] else None
    lo, hi = _V014_RANGES[name]
    return v if isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi else None


# ---------------------------------------------------------------- v0.16 keys (contract C12)
def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _range_pair(v, lo: float, hi: float) -> Optional[list]:
    """``[a, b]`` when ``v`` is two numbers with lo <= a <= b <= hi, else None."""
    if isinstance(v, (list, tuple)) and len(v) == 2 and all(_num(x) for x in v) and lo <= v[0] <= v[1] <= hi:
        return [v[0], v[1]]
    return None


def _v016_my_platforms(v, errors: list) -> object:
    """'auto', or the known platform keys of a list in registry order (unknown ones dropped with a note)."""
    if isinstance(v, str) and v.strip().lower() == MY_PLATFORMS_AUTO:
        return MY_PLATFORMS_AUTO
    if isinstance(v, (list, tuple)):
        bad = [p for p in v if not _registry.is_known(p)]
        if bad:
            errors.append(f"my_platforms 含未知平台 {_short(bad)}（已忽略）")
        return list(_registry.ordered(v))
    errors.append(f"my_platforms = {_short(v)}（已恢复默认 'auto'）")
    return MY_PLATFORMS_AUTO


def _v016_pauses(v: dict, errors: list) -> dict:
    """``paused_platforms`` with known platforms only, reason in PAUSE_REASONS ('user' else), since > 0 (0.0 else)."""
    out: dict = {}
    for p, e in v.items():
        if not _registry.is_known(p):
            errors.append(f"paused_platforms.{str(p)[:40]}（未知平台，已忽略）")
            continue
        e = e if isinstance(e, dict) else {}
        since = e.get("since")
        out[p] = {"reason": e.get("reason") if e.get("reason") in PAUSE_REASONS else "user",
                  "since": float(since) if _num(since) and since > 0 else 0.0}
    return out


def _v016_ig_pacing(v: dict, errors: list) -> dict:
    """DEFAULT_IG_PACING with every valid value of ``v`` (unknown keys dropped, a bad value noted)."""
    out = copy.deepcopy(DEFAULT_IG_PACING)
    if "mode" in v:
        mode = v["mode"].strip().lower() if isinstance(v["mode"], str) else None
        if mode in IG_PACING_MODES:
            out["mode"] = mode
        else:
            errors.append(f"ig_pacing.mode = {_short(v['mode'])}（已恢复默认 'on'）")
    if "rest_s" in v:
        rest = _range_pair(v["rest_s"], 0, _GAP_MAX)
        if rest is None:
            errors.append(f"ig_pacing.rest_s = {_short(v['rest_s'])}（已恢复默认 {DEFAULT_IG_PACING['rest_s']}）")
        else:
            out["rest_s"] = rest
    for k, (lo, hi) in _IG_PACING_RANGES.items():
        if k in v:
            if _num(v[k]) and lo <= v[k] <= hi:
                out[k] = v[k]
            else:
                errors.append(f"ig_pacing.{k} = {_short(v[k])}（已恢复默认 {DEFAULT_IG_PACING[k]}）")
    return out


def _v016_bulk_pacing(v: dict, errors: list) -> dict:
    """DEFAULT_BULK_PACING with the valid entries of ``v``: known platforms or '*', gap_s within 0.._GAP_MAX s,
    daily_cap 0.._DAILY_CAP_MAX (an entry of another platform starts from '*')."""
    out = copy.deepcopy(DEFAULT_BULK_PACING)
    for p, e in v.items():
        if p != "*" and not _registry.is_known(p):
            errors.append(f"bulk_pacing.{str(p)[:40]}（未知平台，已忽略）")
            continue
        if not isinstance(e, dict):
            errors.append(f"bulk_pacing.{p} = {_short(e)}（已恢复默认）")
            continue
        base = copy.deepcopy(out.get(p) or out["*"])
        if "gap_s" in e:
            gap = _range_pair(e["gap_s"], 0, _GAP_MAX)
            if gap is None:
                errors.append(f"bulk_pacing.{p}.gap_s = {_short(e['gap_s'])}（已恢复默认 {base['gap_s']}）")
            else:
                base["gap_s"] = gap
        if "daily_cap" in e:
            cap = e["daily_cap"]
            if isinstance(cap, int) and not isinstance(cap, bool) and 0 <= cap <= _DAILY_CAP_MAX:
                base["daily_cap"] = cap
            else:
                errors.append(f"bulk_pacing.{p}.daily_cap = {_short(cap)}（已恢复默认 {base['daily_cap']}）")
        out[p] = base
    return out


def _load_v016(s: "Settings", data: dict, errors: list) -> None:
    """``Settings.load`` of the v0.16 keys (their types were checked by the generic pass, except ``my_platforms``):
    values, the ``health_probe`` <-> ``health_probe_scope`` pair (a file without the scope - v0.15's - takes it from
    ``health_probe``) and ``auto_update_kernel`` (a file without it takes ``check_updates``)."""
    s.my_platforms = _v016_my_platforms(data["my_platforms"], errors) if "my_platforms" in data \
        else MY_PLATFORMS_AUTO
    raw = data.get("health_probe_scope")
    scope = raw.strip().lower() if isinstance(raw, str) else ""
    if isinstance(raw, str) and scope not in HEALTH_PROBE_SCOPES:      # (a wrong type: noted by the generic pass)
        errors.append(f"health_probe_scope = {_short(raw)}（已按 health_probe 恢复）")
    if scope not in HEALTH_PROBE_SCOPES:
        scope = "mine" if s.health_probe else "off"
    s.health_probe_scope, s.health_probe = scope, scope != "off"
    s.paused_platforms = _v016_pauses(s.paused_platforms, errors)
    s.ig_pacing = _v016_ig_pacing(s.ig_pacing, errors)
    s.bulk_pacing = _v016_bulk_pacing(s.bulk_pacing, errors)
    if not 0 <= s.bulk_breaker <= _BREAKER_MAX:
        errors.append(f"bulk_breaker = {_short(s.bulk_breaker)}（已恢复默认 {DEFAULT_BULK_BREAKER}）")
        s.bulk_breaker = DEFAULT_BULK_BREAKER
    if "auto_update_kernel" not in data:
        s.auto_update_kernel = bool(s.check_updates)
    s.last_seen_version = s.last_seen_version.strip()[:40]
    s._probe_pair = (s.health_probe, s.health_probe_scope)


_BAD_PATH_CHARS = re.compile(r'[<>"|?*\x00-\x1f]')


def bt_dir_problem(bt_dir: object, out_dir: object = "") -> str:
    """Why ``bt_dir`` cannot be the BT folder ('' = it can; '' itself means <下载目录>\\bt): an absolute folder path
    that is neither the download dir itself nor inside one of its platform folders (``models.LIBRARY_PLATFORMS``:
    there the library and 文件夹改名 would take a torrent for an author's posts).  Only the path is looked at, never
    the disk (an external drive that is not connected keeps its setting).  Settings.load and the settings dialog."""
    if not isinstance(bt_dir, str):
        return "不是文件夹路径"
    p = bt_dir.strip()
    if not p:
        return ""
    if _BAD_PATH_CHARS.search(p) or ":" in p[2:] or not Path(p).is_absolute():
        return "不是完整的文件夹路径"
    out = str(out_dir or "").strip()
    if not out:
        return ""
    d, root = os.path.normcase(os.path.normpath(p)), os.path.normcase(os.path.normpath(out))
    if d == root:
        return "不能是下载目录本身"
    try:
        inside = os.path.commonpath([d, root]) == root
    except ValueError:                      # another drive
        inside = False
    if inside:
        first = d[len(root):].lstrip("\\/").split(os.sep)[0]
        if first in LIBRARY_PLATFORMS:
            return f"不能放在下载目录的平台文件夹（{first}）里"
    return ""


def refresh_bt_spec(spec: "TaskSpec", s: Settings, *, probe_root: bool = True) -> None:
    """``MainWindow._refresh_spec`` of a BT task (contract C4), right before each start and when the settings change:

    * ``spec.out_dir`` = the save root the torrent is pinned to: ``options.bt['root']``, else the ``root`` of its state
      file (``torrent_meta.load_state``: the engine pins it at the first start; it is copied into ``options.bt`` then,
      with its ``incomplete`` folder and its file selection - also after a v0.13 run dropped ``options.bt``).  A
      torrent that never started, or has no data left at its pinned root (``torrent_meta.keeps_root``: deleted with
      its data, then added again), takes the current BT root (:meth:`Settings.bt_root`);
    * ``options.bt`` keeps ``models.BT_KEPT`` (when their type is right) and gets the BT settings (:meth:`bt_limits`);
    * none of the web options: speed_limit_kb / file_workers / chunks / dates / 只补新内容 / 最多 N 条 / 画质 and
      size caps / images / videos / captions / sleep go back to the ``TaskOptions`` defaults; ``min_free_mb`` (保留空间)
      and ``dry_run`` as for every task;
    * no proxy, no cookies."""
    from .bt_policy import require_bt_available

    require_bt_available()
    # GUI input defers target-drive inspection and conservatively keeps a known pinned root. The
    # scheduler's default refresh still verifies whether data remains there before starting.
    from . import torrent_meta as TM

    opts = spec.options
    old = opts.bt if isinstance(getattr(opts, "bt", None), dict) else {}
    bt = _kept_bt(old)
    ident = TM.magnet_ident(spec.url)
    saved = TM.load_state(ident) if ident else {}
    root = bt.get("root") or saved.get("root") or ""
    if root and ident and probe_root:
        # v0.14 review known (a): the pinned root only while the torrent has data there (or its drive is away)
        same = os.path.normcase(os.path.abspath(str(saved.get("root") or ""))) == os.path.normcase(
            os.path.abspath(root))
        inc = bt.get("incomplete") or (saved.get("incomplete") if same else "") or ""
        if not TM.keeps_root(ident, root, inc, str(saved.get("final") or "") if same else ""):
            root = ""
    if root:
        bt["root"] = root
        inc = bt.get("incomplete") or (saved.get("incomplete") if saved.get("root") == root else "")
        bt["incomplete"] = inc or (TM.incomplete_dir(root, ident) if ident else "")
    else:
        bt.pop("root", None)
        bt.pop("incomplete", None)
    if "files" not in bt and "files" in saved:
        bt["files"] = saved["files"]
    bt.update(s.bt_limits())
    # Refresh hooks may fail independently of worker startup. The same explicit
    # intent is validated at the actual BT worker boundary as well.
    from .resource_limits import apply_bt_resource_limit

    bt = apply_bt_resource_limit(bt)
    blank = TaskOptions()
    for k in ("max_items", "images", "videos", "file_workers", "chunks", "sleep", "stop_on_existing", "captions",
              "date_from", "date_to", "speed_limit_kb", "max_height", "max_file_mb"):
        setattr(opts, k, getattr(blank, k))
    opts.min_free_mb = int(s.reserve_gb() * 1024)
    opts.bt = bt
    spec.out_dir = root or s.bt_root()
    spec.proxy = None
    spec.cookies = None


def _kept_bt(old: dict) -> dict:
    """The ``models.BT_KEPT`` entries of ``old`` whose type is right: strings, ``files`` None or indices, ``peers``
    a list of strings."""
    out: dict = {}
    for k in BT_KEPT:
        if k not in old:
            continue
        v = old[k]
        if k == "files":
            if v is None:
                out[k] = None
            elif isinstance(v, list) and all(isinstance(i, int) and not isinstance(i, bool) and i >= 0 for i in v):
                out[k] = sorted(set(v))
        elif k == "peers":
            if isinstance(v, list) and all(isinstance(x, str) for x in v):
                out[k] = list(v)
        elif k == "resource_down_kb":
            if type(v) is int and 1 <= v <= 1024 * 1024:
                out[k] = v
        elif isinstance(v, str) and v.strip():
            out[k] = v.strip()
    if "resource_down_kb" in old:
        cap = old["resource_down_kb"]
        if type(cap) is not int or not 1 <= cap <= 1024 * 1024:
            raise ValueError("资源搜索任务的限速值无效，请重新选择限速后添加")
        out["resource_down_kb"] = cap
    return out


_custom_warned: set[tuple[str, str]] = set()      # (platform, url) whose fallback was logged already


def _short(v) -> str:
    s = repr(v)
    return s if len(s) <= 40 else s[:37] + "..."


def system_proxy() -> Optional[str]:
    """Read the Windows 'Internet Options' proxy (what Clash/v2rayN set)."""
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings") as k:
            enabled = winreg.QueryValueEx(k, "ProxyEnable")[0]
            server = winreg.QueryValueEx(k, "ProxyServer")[0]
        if not enabled or not server:
            return None
        if "=" in server:  # "http=127.0.0.1:7890;https=..."
            parts = dict(p.split("=", 1) for p in server.split(";") if "=" in p)
            server = parts.get("https") or parts.get("http") or next(iter(parts.values()))
        if "://" not in server:
            server = "http://" + server
        return server
    except Exception:
        return None
