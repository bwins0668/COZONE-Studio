"""Subscribed profiles / collections (%APPDATA%\\COZONE\\subscriptions.json).

A subscription is a profile (or collection) link the user wants to re-check
from time to time. "Updating" a subscription means adding an incremental
profile task for it through the normal scheduler; the GUI records when the
task finished and how many new files it brought.

File format: a JSON list of objects
    {"url", "platform", "kind", "ident", "name", "added", "last_run", "last_new",
     "last_ok", "fail_streak", "last_error_kind", "last_error"}
``added`` / ``last_run`` are Unix timestamps (0 = never), ``last_new`` is the
number of files the last run downloaded.  ``last_ok`` / ``fail_streak`` /
``last_error_kind`` (an ``ErrorKind`` value) / ``last_error`` describe the
outcome of the latest run(s); older files without them load as "never failed".
``images`` / ``videos`` (bool or null) and ``max_height`` (a settings.QUALITY_HEIGHTS value or null) are the
per-subscription download choice (v0.8); null / missing = follow the main window and the settings.

v0.11: a subscription update no longer reads the input box's one-off options: it downloads every post, no
date range, captions as saved in the settings.  ``max_items`` (int or null) and ``captions`` (bool or null)
override that per subscription.  ``last_outcome`` ("ok" / "partial" / "failed", '' in older files) tells a
run that downloaded files but also had failed files or ran into a login problem ("partial": the failure
streak is kept) from a clean one.  ``name_auto`` marks a name filled in from the author folder (a user rename
clears it).  Share short links are resolved (:func:`resolve_link`, network) before they are added.

v0.12:
* ``paused`` (bool): left out of automatic and tray updates (a manual 更新 still works);
* ``interval_hours`` (0 = follow the global 订阅自动更新间隔, else every N hours; 24 = 每天) and ``last_check``
  (when the automatic updater last queued it);
* ``notify`` (bool, default true): false = never a tray balloon for this subscription (the notice history still
  gets it); ``alert_kind`` / ``alert_at``: the problem last reminded (``core.notify_policy.problem_due``);
* ``local_at`` / ``local_error``: the latest run that ended because of this machine (disk full ...): not a
  failure, the streak and the back-off stay as they were;
* ``key_version``: 1 once the subscription's key is the v0.12 one (:func:`migrate_legacy_keys`).
Older files load with the defaults; v0.11 ignores these fields (a paused subscription runs again there).

v0.13 (contract C1):
* a B站 UP主's 图文 / 动态 page is subscribed as the UP主's works page (:func:`subscription_url`, in add and 修改链接),
  so an update downloads what the subscription's own 图片 / 视频 choice says; same key, so either one after the other
  is 「已订阅」;
* ``key_version`` 2 (:func:`migrate_links`, run first by :func:`migrate_legacy_keys`): a stored subscription of a
  link v0.13 refuses but v0.12 downloaded the whole account for (X 精选 / 文章 / 超级关注, Threads 转发 / 回复, TikTok
  直播) takes the account's own link, one of a B站 动态 / 图文 page the works page (its 「暂不支持」 run record goes).
  The key stays, so name, own settings, run records and the library's 「新」 stay too.

v0.13 (G4): ``login_paused`` (a time, 0 = not; written only while set): 「先暂停这些订阅」 of the first-login notice
paused it, and 「恢复登录前暂停的订阅」 brings back exactly these (a 恢复 by hand ends the record too).

v0.14 (contract C1): a magnet link is never subscribable (``WHY_BT``); YouTube channels and playlists are, by the
router's keys (which keep the case of channel and list ids).

v0.16 (G4): a file that cannot be read is copied aside (``subscriptions.damaged-<time>.json``, ``SubscriptionStore.
damaged``) and never overwritten while the store is in that state (``restore_backup`` / ``start_over`` end it); every
removal first writes ``subscriptions.json.bak`` (the list before it) and can be undone (``undo_remove``); a save is
flushed to the disk before it replaces the file, and a failed one is remembered (``save_failed``).
"""
from __future__ import annotations

import functools
import json
import logging
import os
import time
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import parse_qs, urlparse, urlunparse

from . import platforms as _registry
from . import router as _router
from . import durable
from .models import LinkKind, Platform
from .router import classify, extract_urls
from .settings import quality_label, subscriptions_file, valid_height

_log = logging.getLogger("cozone.subscriptions")

# only "everything of this user / list" links make sense as a subscription
SUBSCRIBABLE_KINDS = (LinkKind.PROFILE, LinkKind.COLLECTION)
# platforms whose App share short links can point at a profile (resolved before they are added); Instagram
# /share/… and X t.co links only ever point at one post.  v0.18: the descriptors' short_profiles, in registry order
PROFILE_SHORT_PLATFORMS = tuple(Platform(p.key) for p in _registry.REGISTRY if p.short_profiles)

# user-facing label of a failed run's ErrorKind (core/errors.py values; v0.12 "local": disk full / drive missing /
# network down)
ERROR_KIND_LABELS = {"rate_limited": "限流", "need_login": "需要登录", "need_verify": "需要验证",
                     "unsupported": "当前版本不支持", "permanent": "链接失效或不存在", "transient": "网络或接口错误",
                     "incomplete": "列表不完整", "partial": "部分文件失败", "local": "本机问题"}

# why a link cannot be subscribed (shown in the 订阅 window / notices)
WHY_SINGLE = "单个作品不能订阅，请分享作者主页"
WHY_SHORT_SINGLE = "这类分享链接只指向单个作品，不能订阅"
WHY_NOT_PROFILE = "不是主页或合集链接"
WHY_UNKNOWN = "不是支持的平台链接"
WHY_TAB = "暂不支持订阅「{tab}」列表，只能订阅作品页"
WHY_RESOLVE = "无法解析短链接（{err}）"
WHY_BT = "磁力链接 / 种子不能订阅"                # v0.14
WHY_SITES = "其他网站的链接暂不支持订阅"          # v0.17: a link core.sites judged as 其他网站's

_KEEP = object()                 # set_override: "leave this field as it is"
# folder names the engines use when they do not know the author (B站 未知UP主 / 收藏夹, yt-dlp 其他 / 番剧)
FALLBACK_AUTHORS = ("未知UP主", "其他", "番剧", "收藏夹")

# v0.12 per-subscription check interval (0 = follow the global setting); the 订阅 window offers these
INTERVAL_CHOICES = (0, 1, 3, 6, 12, 24)
MAX_INTERVAL_HOURS = 168
KEY_VERSION = 2                  # Subscription.key_version once migrate_legacy_keys / migrate_links are done
KEYS_V012 = 1                    # the v0.12 key migration (B站 list ids) is done from this key_version on
# v0.13: tab links whose subscriptions downloaded the whole account before (key <platform>:profile:<user>)
WHOLE_ACCOUNT_TABS = {Platform.X: {_router.X_TABS[k] for k in ("highlights", "articles", "superfollows")},
                      Platform.THREADS: set(_router.THREADS_TABS.values()),
                      Platform.TIKTOK: {_router.TIKTOK_TABS["live"]}}
# 修改链接… (v0.12)
WHY_RELINK_PLATFORM = "新链接和原订阅不是同一个平台"
WHY_RELINK_KIND = "新链接的类型（主页 / 合集）和原订阅不同"
WHY_RELINK_TAKEN = "新链接已经是另一个订阅「{name}」"
WHY_RELINK_GONE = "这个订阅已经不在列表里了"


def interval_text(hours: int) -> str:
    """'跟随全局' / '每天' / '每 6 小时'."""
    h = int(hours or 0)
    if h <= 0:
        return "跟随全局"
    return "每天" if h == 24 else f"每 {h} 小时"


def legacy_key(url: str) -> str:
    """The v0.11 key of a link (``Route.legacy_key``: a B站 list without its list id); '' for junk."""
    try:
        r = classify(url)
    except ValueError:
        return ""
    if r.platform != Platform.UNKNOWN and r.ident:
        return r.legacy_key()
    return url.strip().rstrip("/").lower()


def kind_label(kind: str) -> str:
    k = str(getattr(kind, "value", kind) or "")
    return ERROR_KIND_LABELS.get(k, k or "失败")


def sub_key(url: str) -> str:
    """Identity of a link: same platform + kind + user id → same subscription (``Route.key``; v0.12: a B站 list
    also by its list id).  A link the router cannot place is keyed by its own text."""
    r = classify(url)
    if r.platform != Platform.UNKNOWN and r.ident:
        return r.key()
    if r.platform.value in ("unknown", "sites") and ("://" in url or "." in url.split("/", 1)[0]):
        from .sites import url_key
        return url_key(url)
    return url.strip().rstrip("/").lower()


def subscription_url(url: str) -> str:
    """The link a subscription of ``url`` keeps (v0.13): ``Route.url``, except that a B站 UP主's 图文 / 动态 page
    (``Route.section``) becomes the works page https://space.bilibili.com/<mid> (same key).  A one-off task of such
    a link keeps the link itself (the 图文 page then downloads only the 图文)."""
    r = classify(url)
    if r.platform == Platform.BILIBILI and r.kind == LinkKind.PROFILE and r.section and r.ident:
        return _router.BILI_SPACE_URL.format(mid=r.ident)
    return r.url


def is_short_profile_link(url: str) -> bool:
    """A share short link that may lead to a profile (resolve it, then judge the target)."""
    try:
        r = classify(url)
    except ValueError:                          # urlparse: a malformed IPv6 host in pasted text
        return False
    return r.kind == LinkKind.SHORT and r.platform in PROFILE_SHORT_PLATFORMS


def subscribe_problem(url: str) -> str:
    """Why ``url`` cannot be subscribed as it is ('' = it can).  A short link must be resolved first."""
    try:
        r = classify(url)
    except ValueError:
        return WHY_UNKNOWN
    if r.platform == Platform.UNKNOWN:
        from . import sites

        return sites.subscribable(url) if sites.match_cached(url) is not None else WHY_UNKNOWN
    if r.platform == Platform.BT:
        return WHY_BT
    if r.kind == LinkKind.SHORT:
        return WHY_RESOLVE.format(err="需要先解析") if r.platform in PROFILE_SHORT_PLATFORMS else WHY_SHORT_SINGLE
    tab = _router.unsupported_tab(url)          # G1's table of 喜欢 / 收藏 / 动态 … links (contract ③)
    if tab:
        return WHY_TAB.format(tab=tab)
    if r.kind == LinkKind.SINGLE or _bili_festival_video(r.platform, r.url):
        return WHY_SINGLE
    if r.kind not in SUBSCRIBABLE_KINDS or not r.ident:
        return WHY_NOT_PROFILE
    return ""


def subscription_route(url: str):
    """Use only a cached, explicitly allowed site profile; callers warm the offline matcher off the GUI thread."""
    r = classify(url)
    if r.platform == Platform.UNKNOWN:
        from . import sites
        if sites.subscribable(url):
            return None
        return sites.route(url)
    return r


def _sites_link(url: str) -> bool:
    """v0.17: the matcher already judged ``url`` a 「其他网站」 link (never blocks: a link not judged yet is not)."""
    from . import sites

    m = sites.match_cached(url)
    return m is not None and m.verdict == "ok"


def _has_query(url: str, name: str) -> bool:
    try:
        return any(k.lower() == name for k in parse_qs(urlparse(url).query))
    except ValueError:
        return False


def _bili_festival_video(platform: Platform, url: str) -> bool:
    """festival/<event>?bvid=BV…: where a b23.tv share of one video can land - one video, not a list to follow.
    Only festival pages: a /list/… playlist page also carries the playing video's bvid= and is a real list."""
    if platform != Platform.BILIBILI:
        return False
    try:
        parts = [p for p in urlparse(url).path.split("/") if p]
    except ValueError:
        return False
    return bool(parts) and parts[0].lower() == "festival" and _has_query(url, "bvid")


def is_subscribable(url: str) -> bool:
    """Profile / collection links (not a 喜欢 / 收藏 … tab), and share short links that may lead to one: those
    are resolved by the caller before they are added (``resolve_link``)."""
    return is_short_profile_link(url) or not subscribe_problem(url)


def resolve_link(url: str, proxy: Optional[str] = None) -> tuple[str, str]:
    """``(link, problem)`` for adding ``url`` as a subscription: a share short link is followed to its target
    first (network: call it off the GUI thread), then judged by :func:`subscribe_problem` ('' = subscribable)."""
    if is_short_profile_link(url):
        try:
            final = str(_router.resolve_short(url, proxy) or "")
        except Exception as e:  # noqa: BLE001 - reported to the user, never raised
            return url, WHY_RESOLVE.format(err=type(e).__name__)
        if not final or is_short_profile_link(final):
            return url, WHY_RESOLVE.format(err="没有跳转到作品或主页")
        url = final
    if classify(url).platform == Platform.UNKNOWN:
        from . import sites
        sites.match(url)                       # offline recognition, resolve_link already runs in a FnWorker
    return url, subscribe_problem(url)


def author_folder_name(folder: str, out_dir: str, platform: str, kind: str = LinkKind.PROFILE.value) -> str:
    """The author part of a task folder ``<out_dir>/<platform>/<author>[/<list>]`` ('' when the folder is not
    under it, or is one of the engines' fallback names).  A collection gets ``<author> / <list>``."""
    if not folder or not out_dir or not platform:
        return ""
    base = os.path.normpath(os.path.join(out_dir, platform))
    f = os.path.normpath(folder)
    if not os.path.normcase(f).startswith(os.path.normcase(base) + os.sep):
        return ""
    parts = [p for p in f[len(base) + 1:].split(os.sep) if p]
    if not parts or parts[0].startswith("_") or parts[0] in FALLBACK_AUTHORS or parts[0] == platform:
        return ""
    if kind == LinkKind.COLLECTION.value and len(parts) > 1:
        return f"{parts[0]} / {parts[1]}"
    return parts[0]


def export_text(subs: Iterable["Subscription"]) -> str:
    """The subscription list as text: one link per line, a name the user would recognise after ``  # ``."""
    lines = ["# 订阅列表：每行一个链接，# 后可加名称"]
    for s in subs:
        name = (s.name or "").strip()
        lines.append(f"{s.url}  # {name}" if name and name != s.ident else s.url)
    return "\n".join(lines) + "\n"


def parse_import(text: str) -> list[tuple[str, str]]:
    """``[(link, name)]`` from a text written by :func:`export_text` or any list of links (one per line; a
    ``# name`` after the link is optional, lines starting with ``#`` are comments)."""
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for line in (text or "").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        for u in extract_urls(s):
            if u in seen:
                continue
            seen.add(u)
            rest = s.split(u, 1)[1].strip() if u in s else ""
            name = rest[1:].strip() if rest.startswith("#") else ""
            out.append((u, name[:200]))
    return out


@dataclass
class Subscription:
    url: str
    platform: str
    ident: str
    name: str = ""
    kind: str = LinkKind.PROFILE.value
    added: float = 0.0
    last_run: float = 0.0
    last_new: int = 0
    last_ok: bool = True             # outcome of the latest run (True while it never ran)
    fail_streak: int = 0             # consecutive failed runs (reset by a successful one)
    last_error_kind: str = ""        # ErrorKind value of the latest failure ('' = none)
    last_error: str = ""             # message of the latest failure (kept until the next success)
    # per-subscription download choice (v0.8); None = follow the main window's 图片 / 视频 checkboxes and the
    # per-platform 画质上限 of the settings
    images: Optional[bool] = None
    videos: Optional[bool] = None
    max_height: Optional[int] = None
    # v0.11: None = every post / captions as in the settings
    max_items: Optional[int] = None
    captions: Optional[bool] = None
    last_outcome: str = ""           # "ok" | "partial" | "failed" ('' = never ran or an older file)
    name_auto: bool = False          # the name came from the author folder (refreshed later; a rename clears it)
    # v0.12 (see the module docstring)
    paused: bool = False             # left out of automatic / tray updates
    interval_hours: int = 0          # 0 = follow the global interval; 24 = 每天
    last_check: float = 0.0          # when the automatic updater last queued it
    notify: bool = True              # False: no tray balloon for it (the notice history still gets it)
    alert_kind: str = ""             # failure group last reminded ('' = no unsolved problem reminded)
    alert_at: float = 0.0
    local_at: float = 0.0            # latest run that ended because of this machine (0 = none since a real run)
    local_error: str = ""
    key_version: int = 0             # KEY_VERSION once the start-up migrations ran (migrate_legacy_keys)
    # v0.13: when 「先暂停这些订阅」 (a first 小号 login) paused it (0 = not); saved only when set
    login_paused: float = 0.0

    @property
    def key(self) -> str:
        # cached per url: the 订阅 window looks every row up by key (sub_key -> classify per call made a refresh
        # O(N^2) classify calls).  Not a dataclass field, so it is never saved.
        c = self.__dict__.get("_key_cache")
        if c is None or c[0] != self.url:
            c = (self.url, sub_key(self.url))
            self.__dict__["_key_cache"] = c
        return c[1]

    @property
    def has_override(self) -> bool:
        return (self.images is not None or self.videos is not None or self.max_height is not None
                or self.max_items is not None or self.captions is not None)

    @property
    def outcome(self) -> str:
        """'never' | 'ok' | 'partial' | 'failed' of the latest run."""
        if not self.last_run:
            return "never"
        if self.last_outcome in ("ok", "partial", "failed"):
            return self.last_outcome
        return "ok" if self.last_ok else "failed"

    def media_choice(self, images: bool, videos: bool) -> tuple[bool, bool]:
        """(images, videos) for an update of this subscription, given the main window's choice: the override
        wins where it is set; a combination that would download nothing falls back to the given one."""
        img = images if self.images is None else bool(self.images)
        vid = videos if self.videos is None else bool(self.videos)
        return (img, vid) if (img or vid) else (images, videos)

    def override_text(self) -> str:
        """Compact description of the override for the 订阅 table: '仅图片 · 720p', '原画', '' (= follows global)."""
        parts = []
        i, v = self.images, self.videos
        if i is not None or v is not None:
            if i is True and v is False:
                parts.append("仅图片")
            elif i is False and v is True:
                parts.append("仅视频")
            elif i is True and v is True:
                parts.append("图片和视频")
            elif i is False and v is None:
                parts.append("不下图片")
            elif i is None and v is False:
                parts.append("不下视频")
            elif i is True:
                parts.append("下载图片")
            elif v is True:
                parts.append("下载视频")
        if self.max_height is not None:
            parts.append(quality_label(self.max_height))
        if self.max_items is not None:
            parts.append(f"最多 {self.max_items} 条")
        if self.captions is not None:
            parts.append("保存文案" if self.captions else "不存文案")
        return " · ".join(parts)

    @classmethod
    def from_dict(cls, d: dict) -> "Subscription":
        known = {f.name for f in fields(cls)}
        sub = cls(**{k: v for k, v in d.items() if k in known})
        # tolerate hand-edited / older files: every non-text field must have its declared type, or one bad
        # entry would abort the whole automatic update (sub_backoff_active on last_run="abc", SB1)
        sub.url, sub.platform, sub.ident = str(sub.url or ""), str(sub.platform or ""), str(sub.ident or "")
        sub.name, sub.kind = str(sub.name or ""), str(sub.kind or LinkKind.PROFILE.value)
        sub.added, sub.last_run = _num(sub.added), _num(sub.last_run)
        sub.last_new = int(_num(sub.last_new))
        sub.last_ok = bool(sub.last_ok) if sub.last_ok is not None else True
        sub.fail_streak = max(0, int(_num(sub.fail_streak)))
        sub.last_error_kind = str(sub.last_error_kind or "")
        sub.last_error = str(sub.last_error or "")
        sub.images, sub.videos = _opt_bool(sub.images), _opt_bool(sub.videos)
        if sub.images is False and sub.videos is False:
            sub.images = sub.videos = None          # "download nothing" is not a choice: follow the main window
        sub.max_height = valid_height(sub.max_height) if sub.max_height is not None else None
        sub.max_items = _opt_count(sub.max_items)
        sub.captions = _opt_bool(sub.captions)
        sub.last_outcome = sub.last_outcome if sub.last_outcome in ("ok", "partial", "failed") else ""
        sub.name_auto = sub.name_auto is True
        sub.paused = sub.paused is True
        sub.interval_hours = _interval(sub.interval_hours)
        sub.last_check = _num(sub.last_check)
        sub.notify = _opt_bool(sub.notify) is not False
        sub.alert_kind = str(sub.alert_kind or "")[:40]
        sub.alert_at = _num(sub.alert_at)
        sub.local_at = _num(sub.local_at)
        sub.local_error = str(sub.local_error or "")[:500]
        sub.key_version = max(0, int(_num(sub.key_version)))
        sub.login_paused = _num(sub.login_paused) if sub.paused else 0.0     # (resumed by hand: nothing to restore)
        return sub

    @property
    def interval_text(self) -> str:
        return interval_text(self.interval_hours)

    @property
    def local_pending(self) -> bool:
        """The latest run ended because of this machine (and no real run came after it)."""
        return bool(self.local_at) and self.local_at >= (self.last_run or 0.0)

    def set_override(self, images: Optional[bool], videos: Optional[bool], max_height: Optional[int],
                     max_items=_KEEP, captions=_KEEP) -> None:
        """Set the per-subscription download choice (None = follow global); both media False -> follow.
        ``max_items`` / ``captions`` (v0.11) are left as they are unless given."""
        self.images, self.videos = _opt_bool(images), _opt_bool(videos)
        if self.images is False and self.videos is False:
            self.images = self.videos = None
        self.max_height = valid_height(max_height) if max_height is not None else None
        if max_items is not _KEEP:
            self.max_items = _opt_count(max_items)
        if captions is not _KEEP:
            self.captions = _opt_bool(captions)


def _saved(sub: Subscription) -> dict:
    """What subscriptions.json keeps of ``sub``: every field, v0.13's ``login_paused`` only while it is set (a file
    that never used it keeps the v0.12 keys)."""
    d = asdict(sub)
    if not d.get("login_paused"):
        d.pop("login_paused", None)
    return d


def _clear_run_record(sub: Subscription) -> None:
    """A clean run record (the 「暂不支持」 failures of a link the subscription no longer has go): automatic updates
    neither back off from it nor show it as failed."""
    sub.last_run, sub.last_ok, sub.fail_streak = 0.0, True, 0
    sub.last_outcome = sub.last_error_kind = sub.last_error = ""


def _opt_bool(v) -> Optional[bool]:
    """True / False / None from a saved value; junk -> None (= follow the global choice)."""
    if isinstance(v, bool) or v is None:
        return v
    if isinstance(v, int) and v in (0, 1):
        return bool(v)
    return None


def _opt_count(v) -> Optional[int]:
    """A positive post count from a saved value; 0 / junk -> None (= every post)."""
    if isinstance(v, bool) or v is None:
        return None
    try:
        n = int(v)
    except (TypeError, ValueError):
        return None
    return n if 0 < n <= 1_000_000 else None


def _num(v, default: float = 0.0) -> float:
    """``v`` as a non-negative float; junk (None, text, bool) -> ``default``."""
    if isinstance(v, bool):
        return default
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    return f if 0 <= f < float("inf") else default       # NaN / negative / inf -> default


def _interval(v) -> int:
    """A per-subscription interval in hours from a saved value: 0 (follow global) .. MAX_INTERVAL_HOURS."""
    f = _num(v)
    return int(f) if f <= MAX_INTERVAL_HOURS else 0


BACKOFF_BASE = 600.0          # 10 min after the 1st consecutive failure, doubling per failure
BACKOFF_MAX = 6 * 3600.0      # never wait more than 6 h between automatic attempts
BACKOFF_FROM_STREAK = 2       # a single failure is retried on the next tick


def backoff_seconds(sub: Subscription) -> float:
    """Seconds after the last failed run during which automatic updates leave ``sub`` alone
    (0 = healthy or only one failure): 10 min x 2^streak, capped at 6 h.  A last run that downloaded but had
    failed files (「部分失败」, error kind ``partial``) waits for nothing: the subscription works again, its streak only
    stays for 只看失败 and the row colour (a half-way login problem keeps the back-off)."""
    streak = int(getattr(sub, "fail_streak", 0) or 0)
    if getattr(sub, "last_ok", True) or streak < BACKOFF_FROM_STREAK:
        return 0.0
    if getattr(sub, "last_outcome", "") == "partial" and getattr(sub, "last_error_kind", "") == "partial":
        return 0.0
    return min(BACKOFF_MAX, BACKOFF_BASE * (2 ** streak))


def sub_backoff_active(sub: Subscription, now: Optional[float] = None) -> bool:
    """True while a repeatedly failing subscription should be skipped by the automatic updater."""
    wait = backoff_seconds(sub)
    if wait <= 0:
        return False
    now = time.time() if now is None else now
    return now - _num(getattr(sub, "last_run", 0.0)) < wait


# v0.14 review ux_docs-2: a YouTube channel subscribed by one tab (/videos, /shorts, /streams: one key with the whole
# channel) - adding the whole channel widens it, adding another tab says what is subscribed
YT_SECTION_LABELS = {"videos": "只下视频", "shorts": "只下 Shorts", "streams": "只下直播回放"}
YT_WIDENED = "「{name}」改为订阅整个频道（以前{what}）"
YT_SECTION_TAKEN = "「{name}」已经订阅了（{what}）：要下整个频道请粘贴频道主页，或右键「修改链接…」"


@functools.lru_cache(maxsize=1024)
def yt_section(url: str) -> str:
    """The tab a YouTube channel link names (``Route.section``: videos / shorts / streams), '' for anything else
    (cached: the task table's 类型 cell asks on every paint)."""
    try:
        r = classify(url)
    except Exception:  # noqa: BLE001
        return ""
    return r.section if (r.platform == Platform.YOUTUBE and r.kind == LinkKind.PROFILE) else ""


def type_text(kind: str, platform: str = "", url: str = "") -> str:
    """The 类型 cell of a task / subscription (``KIND_LABELS``).  v0.14 review: a YouTube playlist is 「播放列表」 as
    the preview and the README call it (ux_docs-9); a YouTube channel link of one tab says which (「主页（只下视频）」,
    ux_docs-2).  Every other platform as before."""
    from .models import KIND_LABELS

    k = str(getattr(kind, "value", kind) or "")
    try:
        base = KIND_LABELS[LinkKind(k)]
    except ValueError:
        return k
    if str(platform or "") == Platform.YOUTUBE.value:
        if k == LinkKind.COLLECTION.value:
            return "播放列表"
        sec = yt_section(url) if k == LinkKind.PROFILE.value else ""
        if sec:
            return f"{base}（{YT_SECTION_LABELS.get(sec, sec)}）"
    return base


DAMAGED_PREFIX = "subscriptions.damaged-"      # v0.16: the copy of a file load() could not read
BACKUP_SUFFIX = ".bak"                          # subscriptions.json.bak: the list before the last removal


def run_signature(sub: Subscription) -> tuple:
    """The exact runtime run fact, shared by primary-save proofs and pending-write views."""
    return tuple(getattr(sub, key) for key in ('last_run', 'last_new', 'last_ok', 'fail_streak',
                 'last_error_kind', 'last_error', 'last_outcome', 'local_at', 'local_error'))


@dataclass(frozen=True)
class SubscriptionRunWrite:
    """One runtime application/save observation; the referenced member is never serialized here.

    A later ordinary save may include this in-memory result. Its serial advances, while this
    receipt stays an immutable observation of the original record_run call, not a live save state.
    """
    sub: Optional[Subscription]
    applied: bool
    saved: bool
    save_serial: int
    reason: str


class SubscriptionStore:
    def __init__(self, path: Optional[Path] = None):
        self._path = path
        self.items: list[Subscription] = []
        # v0.14 review ux_docs-2: what ``add`` did besides adding - ("widened" / "section", text); callers clear it
        self.notes: list[tuple[str, str]] = []
        # v0.16: the copy of an unreadable subscriptions.json ('' = the file was fine); while set, save() leaves the
        # file alone (``restore_backup`` / ``start_over``)
        self.damaged = ""
        self.save_failed = ""                     # why the last save failed ('' = it worked)
        self.last_removed: list[tuple[int, Subscription]] = []     # what the last remove() took, for undo_remove
        self.backup_written = False               # the last remove() wrote subscriptions.json.bak first
        self.read_only = False
        self.load_recovered: dict | None = None
        self._save_serial = 0
        self._last_saved_runs: dict[int, tuple[Subscription, str, str, tuple]] = {}
        self.last_run_write: Optional[SubscriptionRunWrite] = None

    # ------------------------------------------------------------------ io
    @property
    def save_serial(self) -> int:
        """Successful main save() calls in this store instance; dedicated backup writes do not count."""
        return self._save_serial

    def run_is_saved(self, sub: Subscription) -> bool:
        """Whether the last successful primary save contained this exact member/link/run fact.

        A later save can exclude a removed member. Its global serial alone never proves inclusion.
        This proof is runtime-only and is not a fresh filesystem check or a recovery format.
        """
        saved = self._last_saved_runs.get(id(sub))
        return bool(saved and saved[0] is sub and saved[1:3] == (sub.url, sub.key)
                    and saved[3] == run_signature(sub))

    @property
    def path(self) -> Path:
        return self._path or subscriptions_file()

    @property
    def backup_path(self) -> Path:
        return self.path.with_name(self.path.name + BACKUP_SUFFIX)

    @classmethod
    def load(cls, path: Optional[Path] = None) -> "SubscriptionStore":
        store = cls(path)
        f = store.path
        result = durable.read_json(f, expect=list)
        store.read_only = result.source == "locked"
        if result.source in ("bak", "locked"):
            store.load_recovered = {"source": result.source, "aside": str(result.set_aside or ""),
                                    "at": result.bak_mtime}
        if result.source == "none":
            store.damaged = str(result.set_aside or f)
        broken = 0
        for d in result.data if isinstance(result.data, list) else ():
            try:
                sub = Subscription.from_dict(d)
            except Exception:  # noqa: BLE001 - one bad row does not discard the good subscriptions
                broken += 1
                continue
            if sub.url and not store.find(sub.url):
                if sub.platform == "sites":
                    promoted = classify(sub.url)
                    if promoted.platform != Platform.UNKNOWN and promoted.kind in SUBSCRIBABLE_KINDS:
                        sub.platform, sub.kind, sub.ident = promoted.platform.value, promoted.kind.value, promoted.ident
                        _log.info("订阅「%s」现在由 %s 下载（以前按其他网站下载）", sub.name, sub.platform)
                store.items.append(sub)
        if result.source == "bak":
            if result.error and result.set_aside is None and f.exists():
                store.damaged = str(f)           # preserve an original that could not be put aside
            else:
                store.save()                    # recover now, while the known-good backup is still intact
        if broken:
            _log.warning("subscriptions.json：跳过 %d 条无法解析的订阅", broken)
        _log.info("已加载 %d 个订阅%s", len(store.items), "（只读）" if store.read_only else "")
        return store

    @staticmethod
    def _set_aside(f: Path) -> str:
        """Copy the unreadable ``f`` to ``subscriptions.damaged-<time>.json`` next to it (the original stays as it
        is); returns the copy's path ('' when it could not be written)."""
        return str(durable.set_aside(f) or "")

    def _write(self, f: Path, items: list) -> None:
        """``items`` to ``f``: a temporary file, flushed to the disk, then put in place (OSError on failure)."""
        # .bak is the explicit snapshot before the last removal. A normal save (including undo) must not
        # rotate the smaller current list over it; atomic flush/fsync/replace and the busy retry still apply.
        durable.atomic_write_text(f, json.dumps([_saved(s) for s in items], ensure_ascii=False, indent=2))

    def save(self) -> bool:
        """Write the list (True when written).  Never while the file on disk could not be read (``damaged``)."""
        if self.read_only:
            self.save_failed = "订阅列表被占用，本次只读，关闭占用程序后重启应用"
            return False
        if self.damaged:
            _log.warning("subscriptions.json 读不出来（已另存为 %s），这次的修改没有写入", Path(self.damaged).name)
            return False
        members = list(self.items)
        saved_runs = {id(sub): (sub, sub.url, sub.key, run_signature(sub)) for sub in members}
        try:
            self._write(self.path, members)
        except OSError as e:
            self.save_failed = f"{type(e).__name__}: {e}"
            _log.warning("订阅列表没能保存（%s）", self.save_failed)
            return False
        self.save_failed = ""
        self._last_saved_runs = saved_runs
        self._save_serial += 1
        return True

    # ------------------------------------------------------------------ v0.16: backup / damaged file
    def backup_items(self) -> Optional[list]:
        """The subscriptions of subscriptions.json.bak (None: none, or it cannot be read either)."""
        try:
            data = json.loads(self.backup_path.read_text("utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, list):
            return None
        out: list[Subscription] = []
        for d in data:
            try:
                sub = Subscription.from_dict(d)
            except Exception:  # noqa: BLE001
                continue
            if sub.url and all(s.key != sub.key for s in out):
                out.append(sub)
        return out

    def restore_backup(self) -> int:
        """The damaged file's way back: the list of subscriptions.json.bak is loaded and written (the damaged copy
        stays).  Returns how many subscriptions (-1: no usable backup)."""
        if self.read_only or (self.damaged == str(self.path) and self.path.exists()):
            return -1
        items = self.backup_items()
        if items is None:
            return -1
        previous, damaged = self.items, self.damaged
        self.items, self.damaged = items, ""
        if not self.save():
            self.items, self.damaged = previous, damaged
            return -1
        return len(items)

    def start_over(self) -> bool:
        """Keep going without the damaged list: later changes are written again (its copy stays where it is)."""
        if self.read_only or not self.damaged or self.damaged == str(self.path) or not Path(self.damaged).is_file():
            return False
        self.damaged = ""
        return True

    def _write_backup(self) -> bool:
        """subscriptions.json.bak = the list as it is now (before a removal)."""
        if self.read_only or self.damaged:
            return False
        try:
            self._write(self.backup_path, self.items)
        except OSError as e:
            _log.warning("订阅列表备份没能写入（%s）", e)
            return False
        return True

    # ------------------------------------------------------------------ queries
    def __len__(self) -> int:
        return len(self.items)

    def __iter__(self):
        return iter(self.items)

    def find(self, url: str) -> Optional[Subscription]:
        key = sub_key(url)
        for s in self.items:
            if s.key == key:
                return s
        return None

    def get(self, key: str) -> Optional[Subscription]:
        """The subscription with this ``key`` (no classify: keys are cached per subscription)."""
        for s in self.items:
            if s.key == key:
                return s
        return None

    def by_keys(self, keys: Iterable[str]) -> list[Subscription]:
        ks = set(keys)
        return [s for s in self.items if s.key in ks]

    # ------------------------------------------------------------------ edits
    def add(self, url: str, name: str = "", save: bool = True) -> tuple[Optional[Subscription], bool]:
        """Add a profile/collection link.

        Returns ``(subscription, created)``; ``(None, False)`` when the link is
        not a supported profile / collection (also a 喜欢 / 收藏 … tab and an unresolved short link).
        ``save=False``: the caller adds many and calls :meth:`save` once (txt import: one write, not one per line).
        A 「喜欢 / 收藏 …」 list subscribed before v0.11 has the same key as the author's works page but can no longer
        be updated: adding the works page turns it into that (name, added date and its own download choices stay) and
        counts as created.  The failures of the old list's updates (「暂不支持」) go with it: the works page starts
        with a clean run record, so automatic updates neither back off from it nor show it as failed.
        v0.13: the link stored is :func:`subscription_url` (a B站 图文 / 动态 page: the UP主's works page).
        """
        if self.read_only or subscribe_problem(url):
            return None, False
        r = subscription_route(url)
        if r is None:
            return None, False
        link = subscription_url(url)
        existing = self.find(r.url)
        if existing:
            if subscribe_problem(existing.url):
                existing.url = link
                _clear_run_record(existing)
                if save:
                    self.save()
                return existing, True
            # v0.14 review ux_docs-2: a YouTube channel subscribed by one tab - the whole channel widens it (name, own
            # settings and run record stay), another tab is told what is subscribed (``notes``)
            had, now = yt_section(existing.url), yt_section(link)
            if had and had != now:
                what = YT_SECTION_LABELS.get(had, had)
                name = existing.name or existing.ident
                if not now:
                    existing.url = link
                    self.notes.append(("widened", YT_WIDENED.format(name=name, what=what)))
                    if save:
                        self.save()
                else:
                    self.notes.append(("section", YT_SECTION_TAKEN.format(name=name, what=what)))
            return existing, False
        default_name = r.ident or urlparse(r.url).path.strip("/").rsplit("/", 1)[-1] or urlparse(r.url).hostname or ""
        sub = Subscription(url=link, platform=r.platform.value, ident=r.ident, name=name or default_name,
                           kind=r.kind.value, added=time.time(), key_version=KEY_VERSION)
        self.items.append(sub)
        if save:
            self.save()
        return sub, True

    def backfill_name(self, url: str, name: str) -> Optional[Subscription]:
        """Use the author folder name for a subscription still showing its id (or a name filled in this way
        before); a name the user typed is never touched.  Returns the subscription when it was renamed."""
        if self.read_only:
            return None
        name = (name or "").strip()[:120]
        sub = self.find(url) if name else None
        if sub is None or name == sub.name:
            return None
        if not (sub.name_auto or not sub.name or sub.name == sub.ident):
            return None
        ident = (sub.ident or "").lower()
        if name.lower() == ident and (sub.name or "").lower() != ident:
            return None                      # the engine fell back to the id (no nickname): keep the name found before
        sub.name, sub.name_auto = name, True
        self.save()
        return sub

    def remove(self, keys: Iterable[str]) -> int:
        """Remove the subscriptions with these keys; returns how many.  v0.16: subscriptions.json.bak is written
        first, and :meth:`undo_remove` puts them back."""
        if self.read_only:
            return 0
        ks = set(keys)
        gone = [(i, s) for i, s in enumerate(self.items) if s.key in ks]
        if not gone:
            return 0
        # (what the 订阅 window says: the .bak was written, or not - a damaged list writes nothing)
        self.backup_written = (not self.damaged) and self._write_backup()
        self.items = [s for s in self.items if s.key not in ks]
        self.last_removed = gone
        self.save()
        return len(gone)

    def undo_remove(self, removed: Optional[list] = None) -> int:
        """Put back what the last :meth:`remove` took (or ``removed``: its ``last_removed``), each at its old place;
        a subscription added again meanwhile stays as it is now.  Returns how many came back."""
        if self.read_only:
            return 0
        removed = list(self.last_removed if removed is None else removed)
        n = 0
        for i, s in sorted(removed, key=lambda e: e[0]):
            if self.get(s.key) is None:
                self.items.insert(min(max(0, int(i)), len(self.items)), s)
                n += 1
        self.last_removed = []
        if n:
            self.save()
        return n

    def rename(self, key: str, name: str) -> None:
        if self.read_only:
            return
        for s in self.items:
            if s.key == key:
                new = name.strip() or s.ident
                if new != s.name:
                    s.name, s.name_auto = new, False
                    self.save()
                return

    def set_override(self, keys: Iterable[str], images: Optional[bool], videos: Optional[bool],
                     max_height: Optional[int], max_items=_KEEP, captions=_KEEP) -> int:
        """Apply one download choice (see :meth:`Subscription.set_override`) to the given subscriptions and save;
        returns how many were changed."""
        if self.read_only:
            return 0
        ks = set(keys)
        n = 0
        for s in self.items:
            if s.key in ks:
                s.set_override(images, videos, max_height, max_items, captions)
                n += 1
        if n:
            self.save()
        return n

    # ------------------------------------------------------------------ v0.12: pause, interval, notify, relink
    def _set_field(self, keys: Iterable[str], name: str, value) -> int:
        if self.read_only:
            return 0
        ks = set(keys)
        n = 0
        for s in self.items:
            if s.key in ks and getattr(s, name) != value:
                setattr(s, name, value)
                n += 1
        if n:
            self.save()
        return n

    def set_paused(self, keys: Iterable[str], paused: bool) -> int:
        """暂停 / 恢复: returns how many changed.  v0.13: 恢复 by hand also ends a 「登录前暂停」 record
        (``login_paused``)."""
        if self.read_only:
            return 0
        ks = set(keys)
        if not paused:
            for s in self.items:
                if s.key in ks:
                    s.login_paused = 0.0
        return self._set_field(ks, "paused", bool(paused))

    def set_interval(self, keys: Iterable[str], hours: int) -> int:
        """检查周期: 0 = follow the global interval, else every ``hours`` (1..168) hours."""
        return self._set_field(keys, "interval_hours", _interval(hours))

    def set_notify(self, keys: Iterable[str], on: bool) -> int:
        """通知 on / off (off: never a tray balloon for these, the notice history still gets them)."""
        return self._set_field(keys, "notify", bool(on))

    def relink_problem(self, sub: Subscription, url: str) -> str:
        """Why ``sub`` cannot take the link ``url`` ('' = it can).  A share short link must be resolved first."""
        if self.read_only:
            return "订阅列表被其他程序占用，本次只读"
        if not any(s is sub for s in self.items):
            return WHY_RELINK_GONE
        why = subscribe_problem(url)
        if why:
            return why
        r = classify(url)
        if r.platform.value != sub.platform:
            return WHY_RELINK_PLATFORM
        if r.kind.value != sub.kind:
            return WHY_RELINK_KIND
        other = self.get(r.key())
        if other is not None and other is not sub:
            return WHY_RELINK_TAKEN.format(name=other.name or other.ident)
        return ""

    def relink(self, sub: Subscription, url: str, save: bool = True) -> tuple[str, str]:
        """修改链接…: ``sub`` takes the link ``url`` - name, own settings, run records and reminder state stay
        with it.  Returns ``(old key, problem)``; ``problem`` non-empty = nothing changed.  The same key (e.g. a
        小红书 link with a fresh xsec_token) only replaces the link; another key (an @name that changed) also
        takes the new id, and a name that was just the old id becomes the new one.  The caller moves the
        library's 「新」 source (``Library.rename_src(old key, sub.key)``).  v0.13: the link stored is
        :func:`subscription_url`."""
        why = self.relink_problem(sub, url)
        if why:
            return "", why
        r = classify(url)
        old_key, old_ident = sub.key, sub.ident
        sub.url = subscription_url(url)
        if r.key() != old_key:
            sub.ident = r.ident
            if not sub.name_auto and (sub.name or "").lower() == (old_ident or "").lower():
                sub.name = r.ident                       # the default name (the old @name) follows
        if save:
            self.save()
        return old_key, ""

    def backoff_seconds(self, sub: Subscription) -> float:
        """How long after its last failed run an automatically updated subscription is left alone:
        0 for a healthy one, else 10 min x 2^streak capped at 6 h (2 failures -> 40 min, 5 -> 5 h 20 min)."""
        return backoff_seconds(sub)

    def record_run(self, url: str, new_files: int, when: Optional[float] = None, ok: bool = True,
                   error_kind: str = "", error: str = "", partial: bool = False) -> Optional[Subscription]:
        """Remember that a task for this link finished (called by the GUI on task completion).

        ``ok=False`` records a failed run: ``fail_streak`` grows, ``last_error_kind`` / ``last_error``
        are kept; a successful run resets the streak and clears the error.  ``partial=True`` (v0.11, with
        ``ok``): files were downloaded but some failed or a login problem stopped the run - the new files
        count, the error is recorded and ``fail_streak`` stays as it is (neither reset nor grown).

        v0.12: a failure of kind ``local`` (this machine: disk full, download drive missing, network down) is no
        failure of the subscription: only ``local_at`` / ``local_error`` are set - streak, back-off, last run and
        outcome stay as they were.  A clean run also ends the reminded problem (``alert_kind``)."""
        if self.read_only:
            self.last_run_write = SubscriptionRunWrite(None, False, False, self.save_serial, "readonly")
            return None
        sub = self.find(url)
        if sub is None:
            self.last_run_write = SubscriptionRunWrite(None, False, False, self.save_serial, "missing")
            return None
        if not ok and str(getattr(error_kind, "value", error_kind) or "") == "local":
            sub.local_at = when or time.time()
            sub.local_error = str(error or "")[:500]
            self._save_run_write(sub)
            return sub
        sub.last_run = when or time.time()
        sub.local_at, sub.local_error = 0.0, ""
        if ok and not partial:
            sub.alert_kind, sub.alert_at = "", 0.0     # solved: the next problem is new again
        if ok and partial:
            sub.last_ok = False
            sub.last_outcome = "partial"
            sub.last_new = int(new_files)
            sub.last_error_kind = str(getattr(error_kind, "value", error_kind) or "partial")
            sub.last_error = str(error or "")[:500]
        elif ok:
            sub.last_ok = True
            sub.last_outcome = "ok"
            sub.last_new = int(new_files)
            sub.fail_streak = 0
            sub.last_error_kind = ""
            sub.last_error = ""
        else:
            sub.last_ok = False
            sub.last_outcome = "failed"
            sub.last_new = 0
            sub.fail_streak = int(sub.fail_streak or 0) + 1
            sub.last_error_kind = str(getattr(error_kind, "value", error_kind) or "")
            sub.last_error = str(error or "")[:500]
        self._save_run_write(sub)
        return sub

    def _save_run_write(self, sub: Subscription) -> None:
        """Observe the actual save result after application; retrying persistence calls save(), not this method."""
        saved = bool(self.save())
        reason = "saved" if saved else "damaged" if self.damaged else "write_failed"
        self.last_run_write = SubscriptionRunWrite(sub, True, saved, self.save_serial, reason)


def migrate_legacy_keys(store: SubscriptionStore, rename_src) -> list[tuple[str, str, int]]:
    """v0.12, once per subscription (``key_version``), at start-up before any add / update: a B站 list subscription
    now has its own key (the list id is part of it), while the library's 「新」 posts its automatic updates brought
    still carry the v0.11 key as source.  For each subscription whose v0.11 key ``L`` differs from its key, the
    posts move over (``rename_src(L, key)``, i.e. ``Library.rename_src``) only when exactly one subscription has
    ``L`` as its v0.11 key and none has it as its current key - otherwise the posts belong to a list link without
    an id of that UP主, or cannot be told apart, and stay.  ``rename_src`` None (no library): nothing is marked,
    the next start tries again.  Returns ``[(old, new, rows moved)]``.
    v0.13: :func:`migrate_links` runs first (it needs no library)."""
    if store.read_only:
        return []
    migrate_links(store)
    pending = [s for s in store.items if int(s.key_version or 0) < KEYS_V012]
    if not pending or rename_src is None:
        return []
    olds: dict[str, int] = {}
    for s in store.items:
        k = legacy_key(s.url)
        olds[k] = olds.get(k, 0) + 1
    current = {s.key for s in store.items}
    out: list[tuple[str, str, int]] = []
    for s in pending:
        old = legacy_key(s.url)
        if old and old != s.key and olds.get(old) == 1 and old not in current:
            try:
                n = int(rename_src(old, s.key) or 0)
            except Exception as e:  # noqa: BLE001 - e.g. a locked library: the next start tries again
                _log.warning("订阅「%s」的「新」来源没能迁移（%s），下次启动再试", s.name or s.ident, type(e).__name__)
                continue
            out.append((old, s.key, n))
            if n:
                _log.info("订阅「%s」换成新的身份，%d 条「新」作品的来源已迁移", s.name or s.ident, n)
        s.key_version = KEY_VERSION
    store.save()
    return out


def _account_url(url: str) -> str:
    """The account's own link for an X / Threads / TikTok tab link: the same host, the first path part (the user)."""
    u = urlparse(url)
    first = next(p for p in u.path.split("/") if p)
    return urlunparse((u.scheme or "https", u.netloc, "/" + first, "", "", ""))


def _link_v013(url: str) -> tuple[str, bool]:
    """``(link, clear)``: the link a subscription stored with ``url`` before v0.13 takes now ('' = it keeps its own);
    ``clear``: its run record is the old link's 「暂不支持」 (a B站 动态 / 图文 page, refused from v0.11 to v0.12)."""
    try:
        r = classify(url)
    except ValueError:
        return "", False
    if r.kind != LinkKind.PROFILE or not r.ident:
        return "", False
    if r.tab in WHOLE_ACCOUNT_TABS.get(r.platform, ()):
        return _account_url(r.url), False
    if r.platform == Platform.BILIBILI and r.section:
        return subscription_url(url), True
    return "", False


def migrate_links(store: SubscriptionStore) -> list[tuple[str, str]]:
    """v0.13 (``key_version`` 2), once per subscription, at start-up before any add / update (run by
    :func:`migrate_legacy_keys`; it needs no library).  A subscription of a link v0.13 refuses but v0.12 downloaded
    the whole account for (``WHOLE_ACCOUNT_TABS``) takes the account's own link; one of a B站 UP主's 动态 / 图文 page
    takes the works page and a clean run record (each update since v0.11 ended 「暂不支持」).  Only when the key stays
    the same: name, own settings, run records and the library's 「新」 stay with it.  One log line per subscription.
    A subscription still waiting for the v0.12 key migration (``key_version`` 0) keeps its version.  Saves when
    anything changed; returns ``[(old link, new link)]``."""
    if store.read_only:
        return []
    out: list[tuple[str, str]] = []
    changed = False
    for s in store.items:
        if int(s.key_version or 0) >= KEY_VERSION:
            continue
        link, clear = _link_v013(s.url)
        if link and link != s.url and sub_key(link) == s.key and not subscribe_problem(link):
            _log.info("订阅「%s」的链接已改为作品页 %s（原链接 %s%s）", s.name or s.ident, link, s.url,
                      "，「暂不支持」的记录已清除" if clear else "")
            out.append((s.url, link))
            s.url = link
            if clear:
                _clear_run_record(s)
            changed = True
        if int(s.key_version or 0) >= KEYS_V012:
            s.key_version = KEY_VERSION
            changed = True
    if changed:
        store.save()
    return out
