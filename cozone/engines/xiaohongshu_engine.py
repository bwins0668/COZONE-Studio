"""小红书 (Xiaohongshu / RED) engine: single notes (images, 实况图, videos) and profiles.

What the web serves without login (measured 2026-11-02, a handful of requests, public notes only):
  * Every note page needs the link's ``xsec_token`` (App 「分享 → 复制链接」 = ``xhslink.com|cn/o/…`` ->
    ``/discovery/item/<id>?xsec_token=…&xsec_source=app_share``; browser links ``/explore/<id>?xsec_token=…``).
    Without one: 404 「当前笔记暂时无法浏览」 (error_code 300031).  Share tokens of ~6+ weeks ago and links the
    platform keeps in the App answer with the security 404 ``/404/sec_…?source=xhs_sec_server``.
  * The H5 note page (mobile user agent) answers anonymously with the whole note (``noteData.data.noteData``),
    including video stream sizes / resolutions and ``video.consumer.originVideoKey`` (the uploaded original,
    e.g. 1056x1880 vs. the 720p streams).  It is tried first.
  * The desktop note page answers too, but only to a request that looks like a browser navigation (Sec-Fetch-* /
    sec-ch-ua headers; a plain request is redirected to /login); it adds the author's profile ``xsecToken`` but
    carries no original video key.  Used as the fallback, and first for notes listed on a (logged-in) profile.
  * Profiles: without a token the desktop page redirects to /login and the H5 page to a captcha (verifyBiz 461);
    with the author's token both list the note cards (title, cover, type, date) but **mask the note ids**
    (desktop ``""``, H5 a random 32-hex id), so no note of a profile can be downloaded without login: the task
    ends with 「需要登录」 (its context menu then offers 「登录 小红书 并重试」).
  * With login cookies (``web_session``, saved by the built-in login dialog) the full build lists the whole
    profile in a hidden browser (``xhs_browser.XhsBrowser``): the real profile page signs its own ``user_posted``
    requests (x-s / x-t) while it is scrolled, the engine only reads the answers.  Each listed note is then
    fetched like a single note (its own token, source ``pc_user``).  The lite build (no browser) gets the newest
    page (~30) from the desktop profile page.  The logged-in paths are untested (no account may be used).
  * Overseas visitors are sent to www.rednote.com (measured 2026-11-02 from Japan), so a login made in the
    built-in browser lives on ``.rednote.com``: page requests then go to the site that holds the login
    (``self.site``), and a rednote.com login may fall back to the anonymous H5 page on xiaohongshu.com.
Media are plain CDN downloads without cookies: images = the original behind the ``fileId`` token on
ci.xiaohongshu.com (+ sns-img-bd mirror; type sniffed after the download, the CDN says octet-stream), videos =
the original (sns-video-bd / hw / qc) or the best stream under 画质上限, live photos = still + ``_live.mp4``.
Files: ``<out>/xiaohongshu/<昵称>/<YYYYMMDD>_<note id>_<n>.<ext>`` (北京时间 date), caption ``<YYYYMMDD>_<id>.txt``.
Risk control: captcha / 安全限制 / HTTP 461 / 471 -> RATE_LIMITED (no further page request in that task),
login wall -> NEED_LOGIN, unavailable note -> NEED_LOGIN anonymously (re-copy the link or log in) / PERMANENT
with login.
v0.11, logged in only: a captcha / 461 / a login the site refuses -> NEED_VERIFY (``NeedVerify``; the scheduler then
holds the platform's logged-in tasks until 「处理验证」, nothing is retried automatically); a login that turns into a
visitor half-way, or ``LOGIN_FAIL_STOP`` notes in a row that ask for a login / come back empty, stop the listing
with a ``need_login`` error event (files kept, listing incomplete); the whole-profile listing stops after
``xhs_browser.LIST_TIMEOUT`` (20 min, listing incomplete: the next run goes on); note pages get a random pause on
top of the request interval.
v0.12: a note the ledger (``.og_notes.txt``) knows complete on disk - or deleted from the library - is never asked
again, in full scans too (``OG_XHS_REFETCH=1`` = v0.11); the time cap, a page that stops loading and risk control
half-way report how deep the listing got (common.finish_listing rounds); a hidden page whose render process died ends
the listing as an interruption (``dy_sign.BROWSER_CRASHED``), never as 「需要登录」; a network that is down keeps its
text (``common.request_error``).
v0.13: such a crash reports its depth like the time cap (a page that dies at the same place in two rounds rests and is
scanned in full every 7 days only); the hidden browser logs its renderer's memory and card count per batch
(``xhs_browser``), and a renderer above ``xhs_browser.MEM_CAP_MB`` ends the listing at its depth like the time cap.
"""
from __future__ import annotations

import hashlib
import os
import random
import re
import sys
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

from ..core import durable
from . import xiaohongshu_parse as X
from .base import (DEFAULT_UA, Engine, MediaDownloader, TooLarge, add_media, caption_exists, file_exists, height_cap,
                   is_dry_run, make_session, note_quality, report_planned, safe_name, user_dir, write_caption)
from .dy_sign import BROWSER_CRASHED, mem_text
from .common import (GAP_TAIL, DateGate, ListDepth, NeedLogin, NeedVerify, PermanentError, RateLimitedError,
                     TransientError, day_str, failed_before, finish_listing, gap_tail, guard, listing_interrupted,
                     make_streak, request_error)
from .netdisk import close_quietly

PLATFORM_LABEL = "小红书"
MIN_SLEEP = 2.0             # seconds between two page requests of one task (settings default: 3 s)
PAGE_JITTER = 0.4           # logged in: up to this share of the interval is added at random to every page request
LOGIN_FAIL_STOP = 3         # logged in: this many notes in a row asking for a login / empty -> stop the listing
SITE = X.SITE
MEDIA_HEADERS = {"Referer": SITE + "/"}
# a desktop page request must look like a browser navigation, or the site redirects it to /login
WEB_HEADERS = {
    "User-Agent": DEFAULT_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
    "sec-ch-ua": '"Chromium";v="140", "Not=A?Brand";v="24", "Google Chrome";v="140"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
}
H5_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_5 like Mac OS X) AppleWebKit/605.1.15 "
         "(KHTML, like Gecko) Version/18.5 Mobile/15E148 Safari/604.1")
H5_HEADERS = {
    "User-Agent": H5_UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9",
}

MISSING_TOKEN = ("链接缺少 xsec_token，小红书不允许直接打开这条笔记：请粘贴 App「分享 → 复制链接」得到的链接，"
                 "或浏览器地址栏里的完整链接（含 xsec_token=…）")
PROFILE_MASKED = ("小红书未登录时主页只显示笔记封面，不提供笔记链接，因此无法下载（主页显示 {shown} 篇{total}）。"
                  "请右键「登录 小红书 并重试」，或在 App 里逐条复制笔记分享链接下载")
PROFILE_LOGIN = ("小红书主页需要登录后才能查看（未登录时网页版会跳转到登录页 / 安全验证）。"
                 "请右键「登录 小红书 并重试」，或在 App 里逐条复制笔记分享链接下载")
SIGNED_REST = ("已获取最新的 {n} 篇笔记；其余笔记{rest}需浏览器翻页。精简版缺少浏览器组件，可使用完整版或逐条复制笔记分享链接下载")
LOGIN_EXPIRED = ("小红书登录状态无效（网页把当前登录当成游客，可能已过期或在别处退出）："
                 "请在「登录管理」里重新登录小红书后重试")
LOGIN_REJECTED = ("小红书拒绝了当前登录（带登录打开主页返回{what}，不带登录可以打开）：登录状态很可能已失效，"
                  "请在「登录管理」里重新登录小红书后重试")
ANON_NOTE = ("小红书对当前登录返回{what}，这篇笔记改为不带登录下载（之后的笔记也先这样请求）；"
             "登录状态可能已失效，需要抓整个主页时请重新登录")
# v0.11, logged in: the site wants a human (the scheduler holds 小红书's logged-in tasks until 「处理验证」)
VERIFY_ACTION = "已暂停带登录的小红书任务：请右键任务「处理验证」，在打开的窗口里完成验证后会自动继续"
CAPTCHA_VERIFY = "小红书要求安全验证（验证码 {code}）。" + VERIFY_ACTION
REJECTED_VERIFY = ("小红书拒绝了当前登录（带登录打开主页返回{what}，不带登录可以打开）。" + VERIFY_ACTION
                   + "（窗口里显示未登录时，在窗口里重新登录即可）")
LOGIN_FAILS = ("连续 {n} 篇笔记要求登录或打不开，登录状态可能已失效，已停止获取（已下载的保留）："
               "请在「登录管理」里重新登录小红书后重试")
LIST_TIMEOUT_MSG = "整页列表已运行 {m} 分钟，本次先停在这里（已下载的保留，下次运行继续补齐）"
# v0.13: the hidden page's renderer grew past xhs_browser.MEM_CAP_MB
MEM_FULL_MSG = "内置浏览器内存超过 {mb} MB，本次先停在这里（已下载的保留，下次运行继续补齐）"
_A1_CHARS = "abcdefghijklmnopqrstuvwxyz0123456789"


def _signal(em, msg: str, kind: str) -> None:
    """The ``error`` event of a problem met half-way (contract ④: warn + error event); doubles without ``error``
    are fine."""
    fn = getattr(em, "error", None)
    if callable(fn):
        fn(msg, kind=kind)


def is_verify(issue: Optional["X.PageIssue"]) -> bool:
    """A page / API answer that wants a human: a captcha (redirect / HTTP 461) or a 461 / 「验证」 refusal."""
    if issue is None:
        return False
    return issue.kind == "captcha" or (issue.kind in ("risk", "rate") and (issue.code == "461"
                                                                          or "验证" in (issue.msg or "")))


def browse_error(issue: Optional["X.PageIssue"], guest: Optional[bool], logged_in: bool = True,
                 what: str = "") -> Optional[Exception]:
    """The error a whole-profile listing ends with when the hidden browser reports ``issue`` / a visitor
    (``guest``): NeedVerify for a verification while logged in, NeedLogin for a login page / visitor,
    RateLimitedError for other risk control, None when there is nothing to say.  Pure (tests / selftest)."""
    if issue is not None and is_verify(issue):
        if logged_in:
            return NeedVerify(CAPTCHA_VERIFY.format(code=issue.code or "461"))
        return RateLimitedError(f"小红书要求安全验证（验证码 {issue.code or '461'}），已停止请求：请稍后再试")
    if issue is not None and issue.kind in ("risk", "rate"):
        return RateLimitedError(f"小红书安全限制（{what or issue.msg or issue.kind}），已停止翻页")
    if (issue is not None and issue.kind == "login") or guest is True:
        return NeedLogin(LOGIN_EXPIRED)
    return None


def anonymous_session(spec):
    """A cookie-less session for the same site (the fallback when the site rejects a login): browser-like headers,
    the task's proxy and fresh device ids, never the login cookies or the stored visitor identity."""
    import requests

    s = requests.Session()
    s.headers["User-Agent"] = DEFAULT_UA
    if spec.proxy:
        s.proxies = {"http": spec.proxy, "https": spec.proxy}
    a1 = X.make_a1(int(time.time() * 1000), "".join(random.choice(_A1_CHARS) for _ in range(30)))
    for name, value in (("a1", a1), ("webId", hashlib.md5(a1.encode("ascii")).hexdigest())):
        s.cookies.set(name, value, domain=".xiaohongshu.com", path="/")
    return s


LEDGER_FILE = ".og_notes.txt"
_LEDGER_STEM = re.compile(r"\d{8}_[0-9a-f]{24}")
_LEDGER_NAME = re.compile(r"i\d{1,3}|v1|v\d{1,3}_live")


class _Ledger:
    """``<folder>/.og_notes.txt``: one line per note whose files were laid out, ``<note id> <stem> <names>``, e.g.
    ``6ae715930000000025019d76 20261101_6ae715930000000025019d76 i1 i2 v2_live`` (``i2`` = image 2 under any
    image extension, ``v1`` = the video, ``v2_live`` = the motion part of image 2).  The whole note is recorded,
    whatever the image / video switches were.  Append-only, the last line of a note wins, unreadable lines are
    ignored.  A note whose wanted files all exist on disk is not requested again (fewer page views for a logged-in
    account); completeness is always decided from the files, never from the record alone.  v0.12: consulted in every
    run, full scans too (a retry after 暂停 / 退出 / the watchdog, a marker's full scan, 「只补新内容」 off);
    ``OG_XHS_REFETCH=1`` restores v0.11 (only with 「只补新内容」)."""

    def __init__(self, folder: Path):
        self.folder = Path(folder)
        self.data: dict[str, tuple[str, list[str]]] = {}
        self._loaded = False

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            text = (self.folder / LEDGER_FILE).read_text("utf-8", errors="replace")
        except OSError:
            return
        for line in text.splitlines():
            parts = line.split()
            # strict shapes only: a hand-edited line can never point outside the folder
            if (len(parts) >= 3 and X.NOTE_ID_RE.fullmatch(parts[0]) and _LEDGER_STEM.fullmatch(parts[1])
                    and parts[1].endswith(parts[0]) and all(_LEDGER_NAME.fullmatch(n) for n in parts[2:])):
                self.data[parts[0]] = (parts[1], parts[2:])

    def add(self, note_id: str, stem: str, names: list[str]) -> None:
        self._load()
        if not names or self.data.get(note_id) == (stem, names) or is_dry_run():
            return
        if not (X.NOTE_ID_RE.fullmatch(note_id) and _LEDGER_STEM.fullmatch(stem)
                and all(_LEDGER_NAME.fullmatch(n) for n in names)):
            return
        self.data[note_id] = (stem, list(names))
        try:
            with open(self.folder / LEDGER_FILE, "a", encoding="utf-8") as f:
                f.write(" ".join([note_id, stem, *names]) + "\n")
        except OSError:
            pass

    def complete(self, note_id: str, images: bool, videos: bool, captions: bool) -> Optional[tuple[str, list[Path]]]:
        """(stem, the wanted files) when every wanted file of the recorded note exists (and its caption, when
        captions are on and there are wanted files); None when the note is unknown or anything is missing.  A note
        the user deleted from the library counts as complete, caption included (``file_exists`` /
        ``caption_exists``): its page is not requested again."""
        self._load()
        rec = self.data.get(note_id)
        if rec is None:
            return None
        stem, names = rec
        found: list[Path] = []
        for name in names:
            if name.startswith("i"):
                if not images:
                    continue
                p = existing_image(self.folder / f"{stem}_{name[1:]}.jpg")
            else:
                if not videos:
                    continue
                p = self.folder / f"{stem}_{name[1:]}.mp4"
                p = p if file_exists(p) else None
            if p is None:
                return None
            found.append(p)
        if captions and found and not caption_exists(self.folder / f"{stem}.txt"):
            return None
        return stem, found


def refetch() -> bool:
    """``OG_XHS_REFETCH=1`` (diagnostics): full scans request every note page again, as v0.11 did."""
    return os.environ.get("OG_XHS_REFETCH", "").strip().lower() in ("1", "true", "yes", "on")


def existing_image(path: Path) -> Optional[Path]:
    """An earlier download of this image under any image extension (the type is only known afterwards)."""
    for ext in X.IMAGE_EXTS:
        p = path.with_suffix(ext)
        if file_exists(p):
            return p
    return None


def _close_dl(dl, *, interrupted: bool) -> None:
    """Wait for ``dl`` only on normal exit; always close the downloader pool and its session quietly."""
    if dl is None:
        return
    try:
        if not interrupted:
            dl.wait()
    finally:
        close_quietly(dl)
        close_quietly(getattr(dl, "session", None))


def fix_image_ext(path: Path) -> Path:
    """Rename a downloaded ``.jpg`` whose bytes are another image type (PNG / WebP / HEIC …); returns the final path."""
    try:
        with open(path, "rb") as f:
            head = f.read(32)
    except OSError:
        return path
    ext = X.sniff_ext(head)
    if not ext or ext == path.suffix.lower():
        return path
    target = path.with_suffix(ext)
    if target.exists():
        return path
    try:
        durable._replace(path, target, durable.GUI_RETRIES, durable.GUI_MAX_WAIT)
        return target
    except OSError:
        return path


class XiaohongshuEngine(Engine):
    name = "xiaohongshu"

    # ------------------------------------------------------------ plumbing
    def run(self, spec, em):
        self.spec, self.em = spec, em
        o = spec.options
        self.sleep = max(float(o.sleep or 0), MIN_SLEEP)
        self.timeout = max(float(o.timeout or 30), 10.0)
        self.s = None
        self._anon = None
        try:
            self.s = make_session(spec)
            self.logged_in = any(c.name == "web_session" and c.value and X.is_host((c.domain or "").lstrip("."),
                                                                                    X.SITE_HOSTS)
                                 for c in self.s.cookies)
            # the site(s) holding the login: page requests go there (its cookies are never sent to the other one)
            self.sites = X.login_sites(self.s.cookies) if self.logged_in else []
            self.site = self.sites[0] if self.sites else X.SITE
            self._good_variant: Optional[tuple[str, bool, bool]] = None    # (site, h5, anonymous) that answered last
            self._anon_warned = False
            self._ledgers: dict[Path, _Ledger] = {}
            self._stored_identity = not self.logged_in and any(c.name == "a1" for c in self.s.cookies)
            self._fresh_tried = False
            self._last_page = 0.0
            self._ensure_device_id()
            if self.logged_in:
                em.log(f"使用小红书登录状态（Cookie，{self.site.split('//', 1)[-1]}）", "debug")
            url = spec.url
            note_id, user_id = X.note_target(url), X.profile_target(url)
            q = X.query_params(url)
            if note_id:
                return self._single(note_id, q)
            if user_id:
                return self._profile(user_id, q)
            raise PermanentError("无法从链接中识别小红书笔记或用户主页（支持 /explore/…、/discovery/item/…、"
                                 "/user/profile/… 和 xhslink 分享链接；分享短链接也可能已经失效）")
        finally:
            close_quietly(self._anon)
            close_quietly(self.s)

    def _ensure_device_id(self, force: bool = False) -> None:
        """The page's own anonymous device cookies ``a1`` / ``webId`` (a browser has them after its first visit);
        generated only when the session has none (a stored visitor identity is reused, core/visitor.py) and never
        next to a user's login cookies."""
        if self.logged_in:
            return
        have = {c.name for c in self.s.cookies if X.is_host((c.domain or "").lstrip("."), X.SITE_HOSTS)}
        if "a1" in have and not force:
            return
        a1 = X.make_a1(int(time.time() * 1000), "".join(random.choice(_A1_CHARS) for _ in range(30)))
        for name, value in (("a1", a1), ("webId", hashlib.md5(a1.encode("ascii")).hexdigest())):
            self.s.cookies.set(name, value, domain=".xiaohongshu.com", path="/")

    def _fresh_identity(self) -> bool:
        """The site answered a stored visitor identity with a security check: drop it (core/visitor.forget) and
        continue once with a fresh one.  False when that was done already / there was none."""
        if not self._stored_identity or self._fresh_tried:
            return False
        self._fresh_tried = True
        try:
            from ..core import visitor
            visitor.forget("xiaohongshu", self.s)
        except Exception:  # noqa: BLE001 - the identity store must never break a task
            pass
        for c in list(self.s.cookies):
            if c.name in ("a1", "webId", "gid", "abRequestId", "xsecappid", "acw_tc"):
                try:
                    self.s.cookies.clear(c.domain, c.path, c.name)
                except KeyError:
                    pass
        self._ensure_device_id(force=True)
        self.em.log("小红书拒绝了保存的访客身份，改用新的访客身份重试一次", "debug")
        return True

    def _media_session(self):
        s = make_session(self.spec, MEDIA_HEADERS)
        s.cookies.clear()                       # the CDN needs no cookies (login cookies stay on page requests)
        return s

    def _anon_session(self):
        if self._anon is None:
            self._anon = anonymous_session(self.spec)
        return self._anon

    def _get_page(self, url: str, h5: bool, anon: bool = False):
        """GET one page, at least ``self.sleep`` seconds after the previous one of this task (``anon``: without
        the login cookies)."""
        gap = self.sleep + (random.uniform(0, self.sleep * PAGE_JITTER) if self.logged_in else 0.0)
        wait = self._last_page + gap - time.monotonic()
        if self._last_page and wait > 0:
            time.sleep(wait)
        s = self._anon_session() if anon else self.s
        try:
            return s.get(url, headers=H5_HEADERS if h5 else WEB_HEADERS, timeout=self.timeout,
                         allow_redirects=True)
        except Exception as e:  # noqa: BLE001 - connection / timeout / proxy errors
            # v0.12: the original text stays (a network that is down -> NetworkDownError, see common.request_error)
            raise request_error(e, "小红书页面请求失败") from e
        finally:
            self._last_page = time.monotonic()

    # ------------------------------------------------------------ notes
    def _load_note(self, note_id: str, token: str, source: str, h5: bool, site: str = X.SITE, anon: bool = False):
        """-> (raw note dict, None) or (None, PageIssue)."""
        r = self._get_page(X.note_page_url(note_id, token, source, h5=h5, site=site), h5, anon)
        try:
            issue = X.classify_final_url(getattr(r, "url", "") or "")
            if issue is None and r.status_code != 200:
                issue = X.issue_from_status(r.status_code) or X.PageIssue("server", str(r.status_code))
            if issue is not None:
                return None, issue
            state = X.extract_state(r.text)
            raw = X.raw_note(state, note_id)
            if raw is None:
                return None, (X.server_issue(state) if state else None) or X.PageIssue("empty")
            return raw, None
        finally:
            close = getattr(r, "close", None)
            if callable(close):
                close()

    def _note_variants(self, prefer_h5: bool) -> list[tuple[str, bool, bool]]:
        """(site, h5, anonymous) pages to ask for a note, in order: H5 / desktop on the login's site
        (``prefer_h5`` decides which first); with a login then the H5 page on xiaohongshu.com *without* the
        login (the note's own token is enough there: a rednote.com login, or a login the site rejects).
        The variant that answered last in this task goes first."""
        out = [(self.site, prefer_h5, False), (self.site, not prefer_h5, False)]
        if self.logged_in:
            out.append((X.SITE, True, True))
        if self._good_variant in out:
            out.remove(self._good_variant)
            out.insert(0, self._good_variant)
        return out

    def _fetch_note(self, note_id: str, token: str, source: str, prefer_h5: bool = True) -> X.Note:
        """The note behind ``note_id`` + its access token (``_note_variants``; the next page is asked only when
        one gave no note and no risk-control answer)."""
        order = self._note_variants(prefer_h5)
        issues: list[X.PageIssue] = []
        i = 0
        while i < len(order):
            site, h5, anon = order[i]
            if anon and self.site == X.SITE and issues and issues[-1].kind not in ("server", "login", "empty"):
                break                              # the note itself is gone / private: no point without login
            raw, issue = self._load_note(note_id, token, source, h5, site, anon)
            if raw is not None:
                note = X.note_from_raw(raw)
                if note.images or note.video:
                    note.note_id = note.note_id or note_id
                    note.xsec_token = note.xsec_token or token
                    note.xsec_source = source
                    self._good_variant = (site, h5, anon)
                    if anon and issues and self.site == X.SITE and not self._anon_warned:
                        self._anon_warned = True
                        self.em.warn(ANON_NOTE.format(what=_issue_text(issues[0])))
                    return note
                issue = X.PageIssue("empty", msg="笔记里没有图片或视频")
            where = ("H5" if h5 else "网页版") + ("（rednote.com）" if site == X.REDNOTE_SITE else "") \
                + ("（不带登录）" if anon else "")
            self.em.log(f"{where}页面没有返回笔记 {note_id}：{issue.kind} {issue.code} {issue.msg}".rstrip(), "debug")
            if issue.kind in ("captcha", "risk", "rate"):
                if self._fresh_identity():
                    continue                       # the same page once more with a fresh visitor identity
                issues.append(issue)
                break                              # risk control: no further request in this task
            issues.append(issue)
            i += 1
        raise self._note_error(issues, note_id, token)

    def _note_error(self, issues: list, note_id: str, token: str):
        def first(*kinds):
            return next((i for i in issues if i.kind in kinds), None)

        if self.logged_in:
            i = next((i for i in issues if is_verify(i)), None)
            if i is not None:                  # v0.11: no automatic retry with the account (hold + 处理验证)
                return NeedVerify(CAPTCHA_VERIFY.format(code=i.code or "461"))
        i = first("captcha")
        if i is not None:
            return RateLimitedError(f"小红书要求安全验证（验证码 {i.code or '461'}），已停止请求：请稍后再试；"
                                    "频繁出现时请调大「请求间隔」，或先在浏览器里打开小红书完成验证")
        i = first("risk")
        if i is not None:
            return RateLimitedError(f"小红书安全限制：{i.msg or '访问频次异常'}"
                                    + (f"（{i.code}）" if i.code else "") + "，请稍后再试")
        i = first("rate")
        if i is not None:
            return RateLimitedError(f"小红书返回 HTTP {i.code}（请求过于频繁 / 风控），请稍后再试")
        if not token:
            return PermanentError(MISSING_TOKEN)
        i = first("unavailable", "not_found")
        if i is not None:
            reason = i.msg or "当前笔记暂时无法浏览"
            text = (f"小红书笔记 {note_id} 无法访问（{reason}）：可能已删除、仅自己可见、仅限 App 内查看，"
                    "或分享链接里的 xsec_token 已过期。请在 App 里重新复制分享链接后重试")
            if self.logged_in:
                return PermanentError(text)
            return NeedLogin(text + "；仍不行时可登录小红书后重试")
        if first("login") is not None:
            hint = "（登录状态可能已失效，请重新登录）" if self.logged_in else "，请右键「登录 小红书 并重试」"
            return NeedLogin("小红书要求登录后才能查看这条笔记" + hint)
        i = first("server")
        if i is not None:
            return TransientError(f"小红书服务器错误（HTTP {i.code}），稍后再试")
        return RateLimitedError("小红书返回的页面里没有笔记数据（通常是触发了风控），请稍后再试")

    def _single(self, note_id: str, q: dict):
        token, source = q.get("xsec_token", ""), q.get("xsec_source", "")
        if not token and not self.logged_in:
            raise PermanentError(MISSING_TOKEN)          # the site answers 300031 for every such request
        note = self._fetch_note(note_id, token, source, prefer_h5=True)
        author = note.nickname or note.user_id or "xiaohongshu"
        what = "视频" if note.type == "video" else f"{len(note.images)} 张图片" + (
            f"（{sum(1 for i in note.images if i.live)} 张实况图）" if any(i.live for i in note.images) else "")
        self.em.log(f"小红书笔记：{note.title or note.note_id} · {author} · {what}")
        dl = MediaDownloader(self.spec, self.em, self._media_session())
        try:
            queued, _ = self._queue(dl, user_dir(self.spec, author, account=note.user_id or ""), note)
        finally:
            _close_dl(dl, interrupted=sys.exc_info()[0] is not None)
        if queued == 0:
            o = self.spec.options
            if not (o.images and o.videos):
                self.em.warn("这条笔记没有符合所选类型（图片 / 视频）的内容")
            else:
                self.em.warn("这条笔记没有可下载的图片或视频")

    # ------------------------------------------------------------ download queue
    def _add_image(self, dl: MediaDownloader, urls: list, path: Path) -> bool:
        """Queue one original image (named ``.jpg``, renamed after the download when the bytes say otherwise).
        Returns True when it exists already (under any image extension)."""
        found = existing_image(path)
        if found is not None or getattr(dl, "dry_run", False):
            return add_media(dl, urls, found or path, MEDIA_HEADERS)
        dl.submit(self._image_job, dl, urls, path)
        return False

    @staticmethod
    def _image_job(dl: MediaDownloader, urls: list, path: Path) -> None:
        em = dl.em
        try:
            found = existing_image(path)
            if found is not None:
                em.file("skip", str(found), "已存在")
                return
            dl.fetch(urls, path, MEDIA_HEADERS)
            em.file("ok", str(fix_image_ext(path)))
        except TooLarge as e:
            em.file("skip", str(path), str(e))
        except Exception as e:  # noqa: BLE001
            em.file("fail", str(path), f"{type(e).__name__}: {e}")

    def _add_video(self, dl: MediaDownloader, ch: dict, path: Path) -> bool:
        """The chosen video; an original with a stream fallback goes through ``_video_job``."""
        if ch.get("fallback") and not getattr(dl, "dry_run", False) and not file_exists(path):
            dl.submit(self._video_job, dl, ch, path)
            return False
        return add_media(dl, ch["urls"], path, MEDIA_HEADERS, ch.get("size"))

    @staticmethod
    def _video_job(dl: MediaDownloader, ch: dict, path: Path) -> None:
        """The original video; when it cannot be fetched, the best stream under the cap (never on 大小上限)."""
        em = dl.em
        try:
            if file_exists(path):
                em.file("skip", str(path), "已存在")
                return
            try:
                dl.fetch(ch["urls"], path, MEDIA_HEADERS, size=ch.get("size"))
            except TooLarge:
                raise
            except Exception as e:  # noqa: BLE001
                fb = ch["fallback"]
                em.warn(f"原画视频下载失败（{type(e).__name__}: {e}），改下载 {fb['q']}p：{path.name}")
                dl.fetch(fb["urls"], path, MEDIA_HEADERS, size=fb.get("size"))
            em.file("ok", str(path))
        except TooLarge as e:
            em.file("skip", str(path), str(e))
        except Exception as e:  # noqa: BLE001
            em.file("fail", str(path), f"{type(e).__name__}: {e}")

    def _ledger(self, folder: Path) -> _Ledger:
        folder = Path(folder)
        if folder not in self._ledgers:
            self._ledgers[folder] = _Ledger(folder)
        return self._ledgers[folder]

    def _queue(self, dl: MediaDownloader, folder: Path, note: X.Note) -> tuple[int, int]:
        """-> (files queued, files that already existed)"""
        o = self.spec.options
        cap = height_cap(self.spec)
        day = day_str(note.time_ms)
        base = safe_name(f"{day}_{note.note_id}", 60)
        if note.type == "video" or (note.video is not None and not note.images):
            plan = ["v1"] if note.video is not None and (note.video.streams or note.video.origin_key) else []
        else:
            plan = [f"i{n}" for n in range(1, len(note.images) + 1)]
            plan += [f"v{n}_live" for n, img in enumerate(note.images, 1) if img.live]
        self._ledger(folder).add(note.note_id, base, plan)
        queued = existing = 0
        if note.type == "video" or (note.video is not None and not note.images):
            if o.videos:
                ch = X.video_choice(note.video, cap)
                if ch["urls"]:
                    note_quality(self.em, cap, ch["q"], ch["best_q"])
                    existing += int(self._add_video(dl, ch, folder / f"{base}_1.mp4"))
                    queued += 1
                else:
                    self.em.warn(f"笔记 {note.note_id} 没有可用的视频地址")
        else:
            for n, img in enumerate(note.images, 1):
                if o.images:
                    existing += int(self._add_image(dl, img.urls, folder / f"{base}_{n}.jpg"))
                    queued += 1
                if o.videos and img.live:                      # 实况图: the motion part
                    ch = X.live_choice(img.live, cap)
                    if ch["urls"]:
                        note_quality(self.em, cap, ch["q"], ch["best_q"])
                        existing += int(add_media(dl, ch["urls"], folder / f"{base}_{n}_live.mp4", MEDIA_HEADERS,
                                                  ch["size"]))
                        queued += 1
        if queued and o.captions:
            self._caption(folder, base, note, day)
        return queued, existing

    def _caption(self, folder: Path, stem: str, note: X.Note, day: str) -> None:
        try:
            write_caption(folder, stem, platform=PLATFORM_LABEL, author=note.nickname or note.user_id or "",
                          date=day, url=X.note_page_url(note.note_id, note.xsec_token, note.xsec_source),
                          title=note.title, text=X.clean_desc(note.desc),
                          extra={"标签": " ".join(f"#{t}" for t in note.tags)})
        except Exception as e:  # noqa: BLE001  (captions must never break a download)
            self.em.log(f"写入文案失败 {stem}: {type(e).__name__}: {e}", "debug")

    # ------------------------------------------------------------ profile
    def _load_profile(self, user_id: str, token: str, source: str) -> X.Profile:
        r = self._get_page(X.profile_page_url(user_id, token, source, site=self.site), h5=False)
        try:
            issue = X.classify_final_url(getattr(r, "url", "") or "")
            if issue is None and r.status_code != 200:
                issue = X.issue_from_status(r.status_code) or X.PageIssue("server", str(r.status_code))
            prof = X.profile_from_state(X.extract_state(r.text), user_id) if issue is None else None
        finally:
            close = getattr(r, "close", None)
            if callable(close):
                close()
        if prof is not None:
            return prof
        issue = issue or X.PageIssue("empty")
        if self.logged_in and issue.kind in ("server", "login") and self._opens_without_login(user_id, token, source):
            raise NeedVerify(REJECTED_VERIFY.format(what=_issue_text(issue)))
        raise self._profile_error(issue, user_id)

    def _profile_error(self, issue: X.PageIssue, user_id: str) -> Exception:
        self.em.log(f"小红书主页 {user_id} 没有返回内容：{issue.kind} {issue.code} {issue.msg}".rstrip(), "debug")
        if issue.kind in ("login", "captcha") and not self.logged_in:
            return NeedLogin(PROFILE_LOGIN)          # anonymous: the profile is behind the login wall / captcha
        if self.logged_in and is_verify(issue):
            return NeedVerify(CAPTCHA_VERIFY.format(code=issue.code or "461"))
        if issue.kind == "login":
            return NeedLogin("小红书要求登录后才能查看该主页（登录状态可能已失效），请重新登录后重试")
        if issue.kind in ("captcha", "risk", "rate"):
            return RateLimitedError(f"小红书安全限制（{issue.msg or issue.kind} {issue.code}".rstrip()
                                    + "），暂时无法打开该主页，请稍后再试")
        if issue.kind in ("unavailable", "not_found"):
            return PermanentError(f"小红书用户 {user_id} 不存在或主页无法访问（{issue.msg or issue.code}）")
        if issue.kind == "server":
            return TransientError(f"小红书服务器错误（HTTP {issue.code}），稍后再试")
        if not self.logged_in:
            return NeedLogin(PROFILE_LOGIN)
        return RateLimitedError("小红书主页没有返回数据（通常是触发了风控），请稍后再试")

    def _profile(self, user_id: str, q: dict):
        if self.logged_in:
            lister = self._make_lister()
            if lister is not None:
                try:
                    return self._profile_browsed(user_id, q, lister)
                finally:
                    try:
                        lister.list_end()
                    finally:
                        lister.close()
        return self._profile_page(user_id, q)

    # ---- one listing run (both paths)
    def _start_run(self, name: str, total: Optional[int], account: str = "") -> dict:
        """``account``: the profile's 24-hex user id (the author folder is found by it, engines/accounts.py)."""
        em = self.em
        folder = user_dir(self.spec, name, account=account)
        gate = DateGate(self.spec.options, em)
        gate.announce()
        return {"name": name, "total": total, "folder": folder, "gate": gate, "posts": 0, "stop": "",
                "dl": MediaDownloader(self.spec, em, self._media_session()),
                "streak": make_streak(self.spec, em, folder), "login_fails": 0,
                "depth": ListDepth()}             # v0.12: how deep the listing got (rounds, common.finish_listing)

    def _stop_half_way(self, run: dict, err: Exception, kind: str) -> None:
        """A login problem in the middle of a listing (contract ④): nothing saved yet -> raise ``err``; else
        keep the files, mark the listing incomplete, warn and send the ``kind`` error event."""
        run["dl"].wait()
        listing_interrupted(self.em, run["folder"], err, run["posts"], f"{run['name']} 的笔记")   # raises at 0
        _signal(self.em, str(err), kind)
        run["stop"] = "interrupted"

    def _take(self, cards: list, run: dict) -> None:
        """Fetch and queue the notes of ``cards`` in order.  Sets ``run["stop"]``: max / date / streak (a
        deliberate stop) or interrupted (the site refused a note page: the listing is marked incomplete).
        Logged in (v0.11): a verification stops at once (``NeedVerify``), ``LOGIN_FAIL_STOP`` notes in a row
        that ask for a login / cannot be opened stop the listing as 「需要登录」.  v0.12: a note the ledger knows
        complete is never requested again, in full scans too (``refetch``); a rate limit reports how deep the listing
        got (``run["depth"]``: rounds; a note whose files failed in an earlier run counts as one that was there,
        ``common.failed_before``)."""
        em, o = self.em, self.spec.options
        gate = run["gate"]
        depth: ListDepth = run["depth"]
        ledger = self._ledger(run["folder"]) if (o.stop_on_existing or not refetch()) else None
        for card in cards:
            day = day_str(card.time_ms) if card.time_ms else ""
            known = ledger.complete(card.note_id, o.images, o.videos, o.captions) if ledger is not None else None
            if known is not None:
                depth.post(True)
                stop = self._take_known(card, known, day, run)
                if stop:
                    run["stop"] = stop
                    return
                continue
            if day:
                dc = gate.check(day, pinned=card.sticky, ident=card.note_id)
                if dc == 1:
                    depth.post(None)
                    continue
                if dc == -1:
                    depth.post(None)
                    run["stop"] = "date"
                    return
            try:
                note = self._fetch_note(card.note_id, card.token, "pc_user", prefer_h5=False)
            except (RateLimitedError, TransientError) as e:  # keep what we have, mark the listing incomplete
                run["dl"].wait()
                cut = depth if isinstance(e, RateLimitedError) else None
                listing_interrupted(em, run["folder"], e, run["posts"], f"{run['name']} 的笔记", depth=cut)
                run["stop"] = "interrupted"
                return
            except NeedVerify as e:                        # logged in, the site wants a human: stop at once
                self._stop_half_way(run, e, "need_verify")
                return
            except (NeedLogin, PermanentError) as e:
                depth.post(None)
                em.warn(f"跳过笔记 {card.note_id}：{e}")
                if self.logged_in:
                    run["login_fails"] = run.get("login_fails", 0) + 1
                    if run["login_fails"] >= LOGIN_FAIL_STOP:
                        self._stop_half_way(run, NeedLogin(LOGIN_FAILS.format(n=run["login_fails"])), "need_login")
                        return
                continue
            run["login_fails"] = 0
            if not day:                                    # the card had no date: filter on the note's own
                dc = gate.check(day_str(note.time_ms), pinned=card.sticky, ident=card.note_id)
                if dc == 1:
                    depth.post(None)
                    continue
                if dc == -1:
                    depth.post(None)
                    run["stop"] = "date"
                    return
            n_files = n_existing = 0
            with guard(em, card.note_id):
                n_files, n_existing = self._queue(run["dl"], run["folder"], note)
            # (v0.12: a note whose files failed in an earlier run is an old one, no new one on top: rounds)
            failed = n_existing < n_files and failed_before(em, run["folder"], note.note_id)
            depth.post(ListDepth.had(n_files, n_existing, failed))
            if n_files:
                run["posts"] += 1
                em.log(f"已获取 {run['posts']} 篇笔记" + (f" / {run['total']}" if run["total"] else ""))
                if o.max_items and run["posts"] >= o.max_items:
                    run["stop"] = "max"
                    return
            if run["streak"].update(n_files, n_existing):
                run["stop"] = "streak"
                return

    def _take_known(self, card: X.Card, known: tuple[str, list[Path]], day: str, run: dict) -> str:
        """A note whose recorded files all exist: report them like the downloader would, without the page
        request.  Returns a stop reason ('' = go on)."""
        em, o = self.em, self.spec.options
        stem, paths = known
        dc = run["gate"].check(day or stem[:8], pinned=card.sticky, ident=card.note_id)
        if dc == 1:
            return ""
        if dc == -1:
            return "date"
        for path in paths:
            em.add_total(1)
            if is_dry_run(self.spec):
                report_planned(em, path, True)
            else:
                em.file("skip", str(path), "已存在")
        if paths:
            run["posts"] += 1
            em.log(f"已获取 {run['posts']} 篇笔记" + (f" / {run['total']}" if run["total"] else "")
                   + "（已下载过，未重新请求）")
            if o.max_items and run["posts"] >= o.max_items:
                return "max"
        if run["streak"].update(len(paths), len(paths)):
            return "streak"
        return ""

    def _end_run(self, run: dict) -> None:
        if run["gate"].skipped:
            self.em.log(f"日期筛选跳过了 {run['gate'].skipped} 篇不在范围内的笔记")

    @staticmethod
    def _partial(run: dict) -> bool:
        """最多 N 篇 / a date range stopped the listing or left notes out: the folder's marker stays
        (``finish_listing(partial=…)``)."""
        return run["stop"] in ("max", "date") or bool(run["gate"].skipped)

    # ---- the profile page only (anonymous, lite build): the newest page of notes
    def _profile_page(self, user_id: str, q: dict):
        em = self.em
        token = q.get("xsec_token", "")
        source = q.get("xsec_source", "") or ("pc_note" if token else "")
        prof = self._load_profile(user_id, token, source)
        name = prof.nickname or user_id
        total = prof.posted
        em.log(f"小红书用户：{name}" + (f"（共 {total} 篇笔记）" if total is not None else "")
               + (f"，主页列出 {len(prof.cards)} 篇" if prof.cards else ""))
        usable = prof.usable
        if not usable:
            if not prof.cards and (total == 0 or (total is None and prof.has_more is False)):
                em.log("该用户没有公开笔记")
                return
            if self.logged_in:
                raise NeedLogin("小红书主页没有返回笔记链接，登录状态可能已失效：请重新登录小红书后重试")
            raise NeedLogin(PROFILE_MASKED.format(shown=len(prof.cards),
                                                  total=f"，共 {total} 篇" if total is not None else ""))
        run = self._start_run(name, total, account=user_id)
        try:
            self._take(usable, run)
        finally:
            _close_dl(run.get("dl"), interrupted=sys.exc_info()[0] is not None)
        if run["stop"] == "interrupted":
            return                                             # listing_interrupted marked the task incomplete
        finish_listing(em, run["folder"], complete=True, partial=self._partial(run))
        self._end_run(run)
        if run["stop"]:
            return                                             # a deliberate stop (max / date / incremental)
        listed = len(prof.cards)
        rest = (total - listed) if (total is not None and total > listed) else 0
        if prof.masked or (not self.logged_in and (rest or prof.has_more)):
            n_rest = prof.masked + rest
            raise NeedLogin(f"已下载主页上的 {run['posts']} 篇笔记；其余"
                            + (f" {n_rest} 篇" if n_rest else "的") + "笔记需要登录小红书后才能获取，"
                            "请右键「登录 小红书 并重试」")
        if rest or prof.has_more:
            em.warn(SIGNED_REST.format(n=listed, rest=f"（还有 {rest} 篇）" if rest else ""))
        if run["posts"] == 0 and run["dl"].added == 0 and not run["gate"].skipped:
            em.warn("没有获取到可下载的笔记")

    # ---- logged in, full build: the whole profile through the hidden browser
    def _make_lister(self):
        """The hidden-browser lister (``xhs_browser.XhsBrowser``), or None: lite build, ``OG_XHS_BROWSER=0`` or
        the browser could not start (then the profile page alone gives the newest page of notes)."""
        if os.environ.get("OG_XHS_BROWSER", "1").strip().lower() in ("0", "false", "no", "off"):
            return None
        from .dy_sign import browser_available

        if not browser_available():
            return None
        try:
            from .xhs_browser import XhsBrowser, cookie_dicts

            return XhsBrowser(cookies=cookie_dicts(self.s.cookies), proxy=self.spec.proxy,
                              log=lambda m: self.em.log(m, "debug"))
        except Exception as e:  # noqa: BLE001 - fall back to the profile page alone
            self.em.warn(f"无法启动内置浏览器内核（{type(e).__name__}: {e}），只获取主页最新一页笔记")
            return None

    def _browse_begin(self, user_id: str, q: dict, lister):
        """Open the profile in the hidden browser on the login's site (the other site when the first one says
        the login is a visitor there).  Returns the first batch; raises when the page refuses."""
        token = q.get("xsec_token", "")
        source = q.get("xsec_source", "") or ("pc_note" if token else "")
        sites = self.sites or [self.site]
        b = None
        for n, site in enumerate(sites):
            if n:
                self.em.log(f"{_host(sites[n - 1])} 上不是登录状态，改用 {_host(site)} 的登录状态", "debug")
            b = lister.list_begin(X.profile_page_url(user_id, token, source, site=site))
            if getattr(b, "crashed", False):
                raise TransientError(BROWSER_CRASHED)    # v0.12: the hidden page died - no login problem
            if b.guest is True and not b.cards and n + 1 < len(sites):
                continue
            # note pages go where the page ended up (the site may redirect) when that site holds the login
            final = X.site_of_host(_host(b.url)) if b.url else ""
            self.site = final if final in sites else site
            break
        if b.issue is not None and not b.cards:
            if b.issue.kind in ("server", "login") and self._opens_without_login(user_id, token, source):
                raise NeedVerify(REJECTED_VERIFY.format(what=_issue_text(b.issue)))
            raise self._profile_error(b.issue, user_id)
        if b.guest is True and not b.cards:
            raise NeedLogin(LOGIN_EXPIRED)
        if b.profile is None and not b.cards:
            raise self._profile_error(X.PageIssue("empty"), user_id)
        return b

    def _opens_without_login(self, user_id: str, token: str, source: str) -> bool:
        """The profile failed with the login: does it open without (then the login is what the site rejects)?"""
        try:
            r = self._get_page(X.profile_page_url(user_id, token, source), h5=False, anon=True)
        except TransientError:
            return False
        try:
            ok = r.status_code == 200 and X.classify_final_url(getattr(r, "url", "") or "") is None \
                and X.profile_from_state(X.extract_state(r.text), user_id) is not None
        finally:
            close = getattr(r, "close", None)
            if callable(close):
                close()
        self.em.log(f"不带登录打开同一主页：{'可以' if ok else '也不行'}", "debug")
        return ok

    def _note_mem(self, mem, final: bool = False) -> None:
        """v0.13: the hidden page's memory (``XhsBrowser.memory``: renderer private bytes, note cards in the page) into
        the task log - debug per batch, once at info when the listing ends (the last reading)."""
        if isinstance(mem, dict) and mem:
            self._last_mem = dict(mem)
            if not final:
                self.em.log(mem_text("小红书", mem), "debug")
        if final and getattr(self, "_last_mem", None):
            self.em.log(mem_text("小红书", self._last_mem, final=True))
            self._last_mem = None

    def _profile_browsed(self, user_id: str, q: dict, lister):
        em = self.em
        em.log("用内置浏览器打开小红书主页（登录状态），边翻页边下载全部笔记…")
        b = self._browse_begin(user_id, q, lister)
        prof = b.profile or X.Profile(user_id=user_id)
        name = prof.nickname or user_id
        total = prof.posted
        em.log(f"小红书用户：{name}" + (f"（共 {total} 篇笔记）" if total is not None else "")
               + (f"；登录账号：{b.me}" if b.me else ""))
        if not b.cards and (total == 0 or b.has_more is False):
            if b.masked:
                raise NeedLogin(LOGIN_EXPIRED)
            em.log("该用户没有公开笔记")
            return
        run = self._start_run(name, total, account=user_id)
        listed = 0
        incomplete = ""
        timed_out = crashed = mem_full = False
        stalls = 0
        try:
            while True:
                self._note_mem(getattr(b, "mem", None))    # v0.13: per batch
                listed += len(b.cards)
                self._take(b.cards, run)
                if run["stop"]:
                    break
                if b.issue is not None:
                    incomplete = f"{b.issue.kind} {b.issue.code} {b.issue.msg}".strip()
                    break
                if b.has_more is False:
                    break
                b = lister.list_next()
                if getattr(b, "crashed", False):           # v0.12: the hidden page's render process died
                    crashed = True
                    break
                if b.timed_out:                            # the whole-profile time cap (xhs_browser.LIST_TIMEOUT)
                    timed_out = True
                    break
                if getattr(b, "mem_full", False):          # v0.13: the renderer passed xhs_browser.MEM_CAP_MB
                    mem_full = True
                    break
                if b.idle:
                    incomplete = "页面滚动没有加载出更多笔记"
                    break
                if b.guest is True and not b.cards:
                    incomplete = "登录状态失效"
                    break
                stalls = 0 if b.cards else stalls + 1
                if stalls >= 3:
                    incomplete = "翻页没有新的笔记"
                    break
        finally:
            _close_dl(run.get("dl"), interrupted=sys.exc_info()[0] is not None)
            self._note_mem(getattr(b, "mem", None), final=True)
        if run["stop"] == "interrupted":
            return                                             # listing_interrupted marked the task incomplete
        self._end_run(run)
        if run["stop"]:
            finish_listing(em, run["folder"], complete=True, partial=self._partial(run))
            return                                             # a deliberate stop (max / date / incremental)
        if crashed:
            # an interruption like any other (files kept, the next run fills the gap), never 「需要登录」 / 风控;
            # v0.13: at this depth, a round like the time cap (a page that dies at the same place every time rests)
            if run["posts"] <= 0:
                raise TransientError(BROWSER_CRASHED)
            cut = run["depth"]
            tail = gap_tail(em, run["folder"], cut)
            em.warn(f"{BROWSER_CRASHED}（已列出 {listed} 篇" + (f" / 共 {total} 篇" if total else "") + "）"
                    + ("" if tail == GAP_TAIL else f"；{tail}"))
            finish_listing(em, run["folder"], complete=False, reason=BROWSER_CRASHED, depth=cut)
            return
        if timed_out or mem_full:
            # v0.12: the time cap ends the listing at this depth (a round, common.finish_listing); v0.13: so does a
            # renderer that grew past its memory cap (before the system kills it)
            msg = (LIST_TIMEOUT_MSG.format(m=f"{_list_timeout() / 60:g}") if timed_out
                   else MEM_FULL_MSG.format(mb=f"{_mem_cap_mb():.0f}"))
            cut = run["depth"]
            tail = gap_tail(em, run["folder"], cut)
            em.warn(msg + f"（已列出 {listed} 篇" + (f" / 共 {total} 篇" if total else "") + "）"
                    + ("" if tail == GAP_TAIL else f"；{tail}"))
            finish_listing(em, run["folder"], complete=False, reason=msg, depth=cut)
            return
        if incomplete:
            err = browse_error(b.issue, b.guest, True, incomplete)
            stopped = err is None and b.issue is None   # the page stopped giving notes (idle / stall)
            if err is None:
                of = f" / 共 {total} 篇" if total else ""
                err = TransientError(f"{incomplete}（已列出 {listed} 篇{of}）")
            # v0.12: a page that stops loading / risk control half-way cuts the listing at this depth (a round)
            cut = run["depth"] if (stopped or isinstance(err, RateLimitedError)) else None
            listing_interrupted(em, run["folder"], err, run["posts"], f"{name} 的笔记列表", depth=cut)  # raises at 0
            if isinstance(err, NeedVerify):
                _signal(em, str(err), "need_verify")       # the scheduler holds the platform
            elif isinstance(err, NeedLogin):
                _signal(em, str(err), "need_login")        # a login that turned into a visitor half-way
            return
        finish_listing(em, run["folder"], complete=True, partial=self._partial(run))
        if total and listed < total:
            em.log(f"主页显示共 {total} 篇，列出 {listed} 篇（其余可能仅自己可见、已删除或被隐藏）")
        if run["posts"] == 0 and run["dl"].added == 0 and not run["gate"].skipped:
            em.warn("没有获取到可下载的笔记")


def _list_timeout() -> float:
    from .xhs_browser import LIST_TIMEOUT

    return float(LIST_TIMEOUT)


def _mem_cap_mb() -> float:
    from .xhs_browser import MEM_CAP_MB

    return float(MEM_CAP_MB)


def _issue_text(issue: X.PageIssue) -> str:
    """「HTTP 500」 / 「登录页」 / … for a message."""
    if issue.kind == "login":
        return "登录页"
    if issue.code.isdigit():
        return f"HTTP {issue.code}" if len(issue.code) == 3 else f"错误 {issue.code}"
    return issue.msg or issue.kind


def _host(url: str) -> str:
    """``https://www.rednote.com/...`` -> ``www.rednote.com`` ('' when unparsable)."""
    try:
        return (urlsplit(url or "").hostname or "").lower()
    except ValueError:
        return ""
