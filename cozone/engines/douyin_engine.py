"""Douyin (抖音) engine: single video / 图文 (incl. live photos), user homepage, collections (mix).

How data is fetched (see ``dy_sign`` for details):
  * single work: pure Python - the mobile share page (iesdouyin.com) is server-side
    rendered when a ``ttwid`` cookie is present and carries the full item; the video
    is downloaded through ``aweme/v1/play/?…&ratio=1080p`` (same file as the web
    API's best gear, no watermark). Start-up is ~1-2 s, no browser needed.
  * user info (nickname / work count): pure Python signed request (``a_bogus``).
  * homepage / collection listings: ``/aweme/v1/web/aweme/post/`` and
    ``/aweme/v1/web/mix/aweme/`` sit behind Douyin's Argus gate (``uifid`` +
    secsdk signature) which cannot be produced in Python yet, so these go through
    the hidden QtWebEngine signer when PySide6-WebEngine is installed. Anonymous
    listings return the newest ~44 works (server side: the second anonymous page is
    refused and the web page itself shows "登录后查看更多作品"); with login cookies every page.
  * beyond what the API returns: when the profile says it has more works than the API
    listed, the engine loads the real user / collection page in the hidden browser and
    scrolls it (``DyBrowser.list_begin / list_next``): the page's own listing requests,
    signed by the page itself, are captured by injected fetch / XHR hooks. Anonymous
    pages hit the login wall right away (the engine then just says so); with login
    cookies the page keeps loading pages the API never returned.
  * logged in (login helper / cookies.txt): 35 works per API page until ``has_more`` = 0. When a
    later page comes back empty (and scrolling does not deliver the rest) or the scrolled page shows
    the login wall, the user is told to log in again (``RELOGIN_ACTION``) and, once works were listed, the
    task gets a ``need_login`` error event (v0.11: it counts as 「需要登录」 although it finished); a slider is
    ``NeedVerify`` with ``CAPTCHA_VERIFY_MSG`` (the scheduler then holds 抖音's logged-in tasks until the
    user solved it in 「处理验证」; an anonymous slider stays a rate limit / ``NeedLogin`` as before). Such a
    listing is marked incomplete (the next run scans everything).  v0.11 also: 「登录账号：<昵称>」 in the log
    (one ``user/profile/self`` request, best effort), a random pause on top of the configured one between
    logged-in API pages, and structure-only samples of the logged-in ``aweme/post`` pages (engines/capture.py).
    An anonymous listing cut at Douyin's limit leaves the folder marker ``ANON_CAP_REASON`` (task not
    flagged), so the first logged-in run ignores 「只补新内容」 once and fetches the older works; files that
    failed in such a run keep the marker as ``failed`` (``finish_listing``: one more scan, then ``gaveup``).
    A run limited by 「最多 N 条」 / a date range keeps that marker (it never listed the older works).
    Collections (``_mix``) are listed by episode, new episodes last: they are always paged to their end; an
    update whose API listing stops short exactly as last time, when the page scroll brought nothing more either
    (login wall, end, nothing loading), does not open the hidden browser again (``MIX_SCROLL_FILE``).
Media files themselves are plain CDN downloads (requests, no cookies needed).
Visitor identity (v0.9): an anonymous task's requests client (``DyClient``) starts with the ttwid /
s_v_web_id / msToken of an earlier task (core/visitor.py) instead of registering a new ttwid each time; a
kept ttwid that stops getting data is forgotten and replaced.  The hidden browser is deliberately left
off-the-record (no persistent profile): the anonymous listing limit is Douyin's login wall, not the
identity; the signer is released after 45 s idle anyway; a profile directory on disk would be locked by
one process at a time and would have to be kept strictly apart from the login helper's cookies.
v0.13: a listing 抖音 cut short (risk control refused an API page, or a logged-in listing gets no further) tells the
scheduler at once (``Emitter.rate_cut``: 抖音 cools down for 2 minutes and its request interval doubles, so the next
抖音 task does not take the 小号 straight into the same refusal); a profile page whose render process died while
scrolling - or a signer page that died during the API pages - reports its depth like the other cuts, so a page that
crashes at the same place every time rests after two rounds (``common.finish_listing``).
"""
from __future__ import annotations

import random
import re
import sys
import time
from typing import Optional
from urllib.parse import parse_qs, urlparse

from . import capture
from .accounts import list_folder
from .base import (Engine, ExistingStreak, MediaDownloader, add_media, date_check, ext_from_url, height_cap,
                   is_dry_run, load_cookiejar, make_session, note_quality, pick_quality, quality_of, safe_name,
                   user_dir, write_caption)
from ..core.errors import is_browser_crash
from .common import (CAP, GAP_TAIL, GAVEUP, DateGate, EngineError, IncompleteMarker, ListDepth, LocalError, NeedLogin,
                     NeedVerify, PermanentError, RateLimitedError, TransientError, UnsupportedError, as_engine_error,
                     day_str, failed_before, finish_listing, full_scan_note, gap_tail, guard, limit_text, local_error,
                     plan_scan, run_range)
from .dy_sign import (BROWSER_CRASHED, SCROLL_TIMEOUT, SCROLL_TIMEOUT_LOGIN, ArgusBlocked, BrowserCrashed,
                      BrowserUnavailable, CaptchaRequired, DyClient, browser_available, mem_text)
from .netdisk import close_quietly

REFERER = "https://www.douyin.com/"
# what the user can do (GUI: the 登录管理 dialog; right-click 「登录 抖音 并重试」 exists on 需要登录 tasks only)
LOGIN_ACTION = "请先在「登录管理」里登录抖音（建议用小号），或右键任务 →「登录 抖音 并重试」"
RELOGIN_ACTION = "请在「登录管理」里对抖音点「重新登录」，然后重试此任务"
# a slider while logged in (v0.11): the scheduler holds 抖音's logged-in tasks until the user solved it
CAPTCHA_VERIFY_MSG = ("抖音要求人机验证（滑块），已暂停带登录的抖音任务：请右键任务 →「处理验证」，"
                      "在打开的窗口里完成验证后会自动继续")
PAGE_JITTER = 0.5           # logged in: up to this share of the request interval is added at random
LOGIN_HINT = ("要下载全部，请先在「登录管理」里登录抖音（建议用小号）后重新下载。"
              "也可以在 设置 →「登录 / Cookie」里改用 cookies.txt。")
LOGIN_WALL_HINT = "未登录时抖音只提供最新的 {n} 个作品；" + LOGIN_HINT
MIX_WALL_HINT = "未登录时抖音只提供该合集的前 {n} 个作品；" + LOGIN_HINT
LOGIN_EXPIRED_HINT = "抖音登录已失效：页面要求登录后才能查看更多作品（已获取 {got} 个作品）。" + RELOGIN_ACTION
LOGIN_REFUSED_HINT = ("已登录，但抖音没有返回更多作品（已获取 {got} 个作品）：登录可能已过期，或触发了风控。"
                      + RELOGIN_ACTION)
LOGIN_FILE_EXPIRED = "保存的抖音登录凭证已于 {day} 到期，可能拿不到全部作品。" + RELOGIN_ACTION
ANON_SLIDER_MSG = ("抖音要求人机验证（滑块，通常是临时风控），稍后会自动重试；如果一直出现，可在「登录管理」里"
                   "登录抖音（建议用小号），在登录窗口里完成滑块后重试")
# folder marker reason of an anonymous listing cut at Douyin's limit (see _streak / _close_listing; the same text is
# common.LEGACY_CAP_REASONS: v0.10 wrote it as a one-line marker)
ANON_CAP_REASON = "未登录：抖音只提供了最新的部分作品"
# 合集 folder: "<logged in 0|1> <episodes the API listed> <updated_to_episode> <how the page scroll ended>" of the
# last scroll that brought nothing more (``_same_shortfall``: an update with the same shortfall does not scroll again)
MIX_SCROLL_FILE = ".og_mix_scroll"
MIX_SCROLL_DONE = ("end", "wall", "idle", "lite")
LITE_HINT = ("精简版缺少抖音主页和合集所需的浏览器组件，可逐个粘贴作品链接下载或使用完整版")


def _retry_tail(logged_in: bool) -> str:
    """Advice after a risk-control refusal."""
    if logged_in:
        return "；如果一直如此，可能是登录已过期：" + RELOGIN_ACTION
    return "；也可以先在「登录管理」里登录抖音（建议用小号）后重试"


# ---------------------------------------------------------------- url parsing
def parse_target(url: str) -> tuple[str, str]:
    """-> (kind, ident) with kind in video|user|mix|''."""
    u = urlparse(url)
    q = parse_qs(u.query)
    for key in ("modal_id", "vid", "aweme_id"):
        if q.get(key) and q[key][0].isdigit():
            return "video", q[key][0]
    parts = [p for p in u.path.split("/") if p]
    for i, p in enumerate(parts[:-1]):
        nxt = parts[i + 1]
        if p in ("video", "note", "slides") and nxt.isdigit():
            return "video", nxt
        if p == "user" and nxt != "self":
            return "user", nxt
        if p in ("collection", "mix") and nxt.isdigit():
            return "mix", nxt
    if q.get("sec_uid"):
        return "user", q["sec_uid"][0]
    return "", ""


# ---------------------------------------------------------------- media picking
def _urls(addr) -> list[str]:
    return [x for x in ((addr or {}).get("url_list") or []) if x]


# ``ratio=`` values the play endpoint resolves (an upper bound: the best gear not above it)
RATIOS = (1080, 720, 540, 360)


def _ratio_for(max_height: int) -> int:
    """The ``ratio`` to request for a quality cap: the largest standard ratio <= the cap, else the
    smallest one (0 = no cap -> 1080p)."""
    if max_height <= 0:
        return RATIOS[0]
    return next((r for r in RATIOS if r <= max_height), RATIOS[-1])


def _play_variants(u: str, max_height: int = 0) -> list[str]:
    """``aweme/v1/playwm/?video_id=…&ratio=720p`` (share page) -> no-watermark URLs,
    1080p first (the redirect target equals the web API's best progressive gear).
    With a quality cap the requested ratio is the cap's ratio (``_ratio_for``) and the page's own
    ratio is kept as an alternative only when it is not above the cap."""
    u = u.replace("/playwm/", "/play/")
    if "/aweme/v1/play/" in u and "ratio=" in u:
        want = _ratio_for(max_height)
        hi = re.sub(r"ratio=\w+", f"ratio={want}p", u)
        m = re.search(r"ratio=(\d+)p", u)
        own_ok = not max_height or (m is not None and int(m.group(1)) <= want)
        if hi == u or not own_ok:
            return [hi]
        return [hi, u]
    return [u]


def video_choice(video: dict, max_height: int = 0) -> dict:
    """The progressive mp4 gear to download -> ``{"urls": [...], "q": p, "best_q": p, "size": bytes|None}``
    (``urls`` empty when the work has no usable address).

    ``bit_rate`` gears (web API): the best gear by short side (then pixels / H.264 / bitrate), or with
    ``max_height`` the best gear not above the cap (else the smallest gear) - ``base.pick_quality``.
    Only the CDN mirrors (``url_list``) of that one gear are returned, so the downloader's
    slow-node / error switch can never land on another quality (a different gear is a
    different file and would be silently downloaded instead). Other gears are not used as
    fallbacks at all; a failed file stays failed and is retried by the scheduler.
    ``size`` = the gear's ``data_size`` (for ``max_file_mb``).  Without gears (share page) the
    ``ratio=`` of the play URL carries the cap (``_play_variants``).
    """
    video = video or {}
    cands = []
    for br in video.get("bit_rate") or []:
        if str(br.get("format") or "mp4").lower() != "mp4":
            continue  # dash = video-only stream
        pa = br.get("play_addr") or {}
        urls = _urls(pa)
        if not urls:
            continue
        w, h = pa.get("width") or 0, pa.get("height") or 0
        try:
            size = int(pa.get("data_size") or 0) or None
        except (TypeError, ValueError):
            size = None
        cands.append({"q": quality_of(w, h), "rank": (w * h, 0 if br.get("is_h265") else 1, br.get("bit_rate") or 0),
                      "urls": urls, "size": size})
    out: list[str] = []
    q = best_q = 0
    size = None
    chosen, best = pick_quality(cands, max_height, rank=lambda c: c["rank"])
    if chosen is not None:
        out = list(chosen["urls"])              # mirrors of the chosen gear only
        q, best_q, size = chosen["q"], best["q"], chosen["size"]
    else:
        for key in ("play_addr_h264", "play_addr", "play_addr_265"):
            out = _urls(video.get(key))
            if out:
                break
        if max_height:                           # share page: the ratio decides on the server
            best_q = quality_of(video.get("width"), video.get("height"))
            q = min(best_q, _ratio_for(max_height)) if best_q else 0
    seen, res = set(), []
    for u in out:
        if u.startswith("https://www.iesdouyin.com/aweme/v1/playwm/?video_id=https"):
            continue  # placeholder the share page puts on 图文 posts
        # ``/aweme/v1/play/?...&ratio=1080p``: the ratio is an upper bound the server resolves to
        # the best available gear, so the 1080p request and the page's own 720p request are
        # alternatives for the same "best gear" redirect, not a lower gear
        # a gear chosen under a cap keeps its own URLs (a ratio rewrite could point at another gear)
        variants = ([u.replace("/playwm/", "/play/")] if chosen is not None and max_height
                    else _play_variants(u, max_height if chosen is None else 0))
        for v in variants:
            if v not in seen:
                seen.add(v)
                res.append(v)
    return {"urls": res, "q": q, "best_q": best_q, "size": size}


def best_video_urls(video: dict, max_height: int = 0) -> list[str]:
    """No-watermark URLs of the chosen progressive mp4 gear (``video_choice``), best first."""
    return video_choice(video, max_height)["urls"]


def best_image_url(img: dict) -> str:
    urls = _urls(img) or list(img.get("download_url_list") or [])
    if not urls:
        return ""

    def score(u: str) -> int:
        p = u.split("?", 1)[0].lower()
        return (2 if (p.endswith(".jpeg") or p.endswith(".jpg")) else 1 if p.endswith(".webp") else 0) \
            - (5 if "water" in p else 0)

    return max(urls, key=score)


def _date(aw: dict) -> str:
    """Asia/Shanghai day of a work (``create_time`` is a unix timestamp)."""
    return day_str(aw.get("create_time") or 0)


def _signal(em, msg: str, kind: str) -> None:
    """The ``error`` event of a login problem met half-way (contract ④: warn + error event); test doubles
    without ``error`` are fine."""
    fn = getattr(em, "error", None)
    if callable(fn):
        fn(msg, kind=kind)


def _listing_error(err: Exception, logged_in: bool = False) -> EngineError:
    """A failed listing / detail request -> structured error (empty body == risk control, a slider ==
    NeedVerify when logged in: only a human can solve it).  v0.12: a network that is down / a full disk (the original
    error text, ``common.local_error``) -> ``NetworkDownError`` / ``DiskFullError``."""
    if isinstance(err, EngineError):
        return local_error(err) or err
    if isinstance(err, BrowserCrashed):
        return TransientError(BROWSER_CRASHED)    # v0.12: the hidden page died - no login problem, no risk control
    if isinstance(err, CaptchaRequired):
        if logged_in:
            return NeedVerify(CAPTCHA_VERIFY_MSG)
        # anonymous: usually passing risk control -> the scheduler cools Douyin down and retries later
        return RateLimitedError(ANON_SLIDER_MSG)
    local = local_error(err)
    if local is not None:
        return local
    msg = str(err)
    if "空响应" in msg or "风控" in msg or "验证" in msg:
        return RateLimitedError(f"抖音接口被风控（{msg}），请稍后再试" + _retry_tail(logged_in))
    if type(err) is RuntimeError:
        return TransientError(msg)
    return as_engine_error(err)


def _api_note(d) -> str:
    """'（抖音返回：…）' for an empty listing page that carries a status message."""
    d = d if isinstance(d, dict) else {}
    msg = str(d.get("status_msg") or "").strip()
    code = d.get("status_code")
    if msg:
        return f"（抖音返回：{msg[:60]}）"
    return f"（status_code {code}）" if code not in (None, 0, "0") else ""


def _capped(folder) -> bool:
    """The folder's marker records an anonymous listing cut at Douyin's limit: a ``cap`` marker (also v0.10's
    one-line one), or the ``cap:`` line a ``failed`` / ``gaveup`` marker - or one the scheduler / 「允许重新下载」
    wrote over the cap - keeps."""
    st = IncompleteMarker(folder).read()
    return st.get("kind") == CAP or bool(st.get("cap"))


def _cap_only(st: dict) -> bool:
    """Marker ``st`` makes a logged-in run scan everything only because of the anonymous cap."""
    return st.get("kind") == CAP or (st.get("kind") == GAVEUP and bool(st.get("cap")))


class _Listing:
    """Progress of one profile / collection enumeration, shared by the API pages and the
    page-scroll batches that may follow them."""

    def __init__(self, limit, streak: ExistingStreak):
        self.limit = int(limit or 0)
        self.streak = streak
        self.ids: set[str] = set()   # every aweme_id seen (API + scroll), for dedup
        self.n_listed = 0            # distinct works enumerated (incl. ones skipped by the date filter)
        self.n_works = 0             # works queued for download
        self.stop = ""               # "limit" | "date" | "streak" once a stop rule fired
        self.incomplete = ""         # reason when the enumeration was cut short (API / scroll failure)
        self.capped = False          # anonymous: stopped at Douyin's limit (not a failure, see _close_listing)
        self.n_dated = 0             # works the date range left out (skipped, or the one that stopped paging)
        self.n_new = 0               # queued works with a file that is not on disk yet
        self.depth = ListDepth()     # v0.12: how deep the listing got (new works on top not counted)
        self.cut = None              # v0.12: the depth Douyin cut the listing at (risk control, the scroll budget,
        #                              a page that stopped loading): counts as a round (common.finish_listing)

    @property
    def done(self) -> bool:
        return bool(self.stop) or self.streak.stopped or (self.limit > 0 and self.n_works >= self.limit)

    @property
    def partial(self) -> bool:
        """The enumeration stopped on purpose before the listing's end, or the date range left works out
        (``finish_listing(partial=…)``: such a run keeps the folder's marker)."""
        return (self.stop in ("limit", "date") or (self.limit > 0 and self.n_works >= self.limit)
                or self.n_dated > 0)


class DouyinEngine(Engine):
    name = "douyin"
    _gate: Optional[DateGate] = None
    logged_in = False
    _account_logged = False

    @property
    def gate(self) -> DateGate:
        """Newest-first date filter / pinned-work detection for the current listing."""
        if self._gate is None:
            self._gate = DateGate(self.spec.options, self.em)
        return self._gate

    # ------------------------------------------------------------ entry
    def run(self, spec, em):
        kind, ident = parse_target(spec.url)
        if not kind:
            raise PermanentError("无法从链接中识别抖音作品 / 用户 / 合集")
        o = spec.options
        self.spec, self.em = spec, em
        self.sleep = max(float(o.sleep or 0), 1.0)
        jar = load_cookiejar(spec)
        session = None
        dl = None
        cl = None
        try:
            session = make_session(spec, {"Referer": REFERER})
            session.cookies.clear()  # media CDN needs no cookies
            dl = MediaDownloader(spec, em, session)
            # anonymous: the requests client keeps its ttwid / s_v_web_id / msToken between tasks (core/visitor.py)
            cl = DyClient(proxy=spec.proxy, cookiejar=jar, log=em.log, visitor_identity=True)
            cl.api_timeout = max(float(o.timeout or 30), 20.0)
            self.cl, self.dl = cl, dl
            self.logged_in = cl.has_login_cookie
            if self.logged_in and kind != "video" and getattr(cl, "login_expired", False):
                # only a hint: the cookies are still sent and Douyin decides
                em.warn(LOGIN_FILE_EXPIRED.format(day=time.strftime("%Y-%m-%d", time.localtime(cl.login_expires))))
            self._gate = DateGate(o, em)  # newest-first listing position, pinned-work detection
            self._last_mem = None
            if kind == "video":
                self._single(ident)
            elif kind == "user":
                self._profile(ident)
            else:
                self._mix(ident)
        finally:
            interrupted = sys.exc_info()[0] is not None
            try:
                if kind != "video":
                    self._note_mem(None, final=True)
                if dl is not None and not interrupted:
                    dl.wait()
            finally:
                close_quietly(dl)
                close_quietly(cl)
                close_quietly(session)

    # ------------------------------------------------------------ API helpers
    def _browser_json(self, path: str, params: dict, page_url: str):
        """Signed GET from inside the hidden browser (Argus-gated endpoints)."""
        try:
            br = self.cl.browser()
        except BrowserUnavailable:
            raise UnsupportedError(LITE_HINT) from None
        if br.ready_url != page_url:
            if getattr(br, "service_pid", 0):
                self.em.log("通过共享的签名服务加载抖音页面（作品列表需要浏览器签名）…")
            else:
                self.em.log("启动内置浏览器内核（抖音作品列表需要浏览器签名）…")
            br.open(page_url)
            self.logged_in = self.logged_in or br.has_login_cookie
        data = br.get_json(path, params)
        self._note_mem(getattr(br, "last_mem", None))           # v0.13: the signer page's memory per request
        return data

    def _note_mem(self, mem, final: bool = False) -> None:
        """v0.13: the hidden page's memory (``DyBrowser.memory``: renderer private bytes, works on the page) into the
        task log - debug per signed page / scroll batch, once at info when the listing ends (the last reading)."""
        if isinstance(mem, dict) and mem:
            self._last_mem = dict(mem)
            if not final:
                self.em.log(mem_text("抖音", mem), "debug")
        if final and getattr(self, "_last_mem", None):
            self.em.log(mem_text("抖音", self._last_mem, final=True))
            self._last_mem = None

    def _api(self, path: str, params: dict, page_url: str):
        """Pure-Python signed GET first; falls back to the browser when Argus blocks."""
        if not self.cl.argus_blocked:
            try:
                return self.cl.get_json(path, params)
            except ArgusBlocked as e:
                self.em.log(str(e), "debug")
        return self._browser_json(path, params, page_url)

    # ------------------------------------------------------------ logged-in extras (v0.11)
    def _page_gap(self) -> int:
        """Milliseconds between two listing pages: the request interval, plus a random share of it when
        logged in (a steady rhythm on an account looks like a bot)."""
        ms = float(getattr(self, "sleep", 0.0) or 0.0) * 1000
        if self.logged_in:
            ms += random.uniform(0, ms * PAGE_JITTER)
        return int(ms)

    def _log_account(self) -> None:
        """Logged in: say which account the cookies belong to (「登录账号：<昵称>」).  One pure-Python request,
        best effort: whatever goes wrong is only logged (debug)."""
        if not self.logged_in or self._account_logged:
            return
        self._account_logged = True
        get = getattr(self.cl, "get_json", None)
        if not callable(get):
            return
        blocked = getattr(self.cl, "argus_blocked", False)
        try:
            d = get("/aweme/v1/web/user/profile/self/", {"publish_video_strategy_type": "2",
                                                          "source": "channel_pc_web",
                                                          "personal_center_strategy": "1"}, retries=1)
            nick = str(((d or {}).get("user") or {}).get("nickname") or "").strip()
        except Exception as e:  # noqa: BLE001 - only a hint
            nick = ""
            self.em.log(f"未能读取登录账号（{type(e).__name__}）", "debug")
        finally:
            try:
                self.cl.argus_blocked = blocked     # this probe must not change how the listing is signed
            except AttributeError:
                pass
        if nick:
            self.em.log(f"登录账号：{nick}")
        else:
            self.em.log("未能确认登录账号（抖音没有返回昵称）", "debug")

    def _capture(self, endpoint: str, d) -> None:
        """Logged in: keep the structure (never the values) of a listing answer (engines/capture.py)."""
        if self.logged_in and isinstance(d, dict) and d:
            capture.record("douyin", endpoint, 200, d)

    def _rate_cut(self, reason: str) -> None:
        """v0.13: 抖音 cut this listing short (risk control, or a logged-in listing that gets no further): tell the
        scheduler (``Emitter.rate_cut``) - 抖音 cools down for 2 minutes and its request interval doubles, so the next
        抖音 task does not take the 小号 straight into the same refusal.  Test doubles without it are fine."""
        cut = getattr(self.em, "rate_cut", None)
        if callable(cut):
            cut(reason)

    # ------------------------------------------------------------ single
    def _single(self, aweme_id: str):
        page = f"https://www.douyin.com/video/{aweme_id}"
        self.cl.open(page)
        aw, err = None, ""
        try:
            aw = self.cl.share_detail(aweme_id)
            if aw is None:
                err = "作品不存在、已删除或仅作者可见"
        except RuntimeError as e:
            err = str(e)
        if not aw and browser_available():
            # the share page hides some works (age-gated, friends-only…): try the web API in the browser
            self.em.warn(f"分享页未返回作品（{err}），改用内置浏览器重试…")
            try:
                d = self._browser_json("/aweme/v1/web/aweme/detail/", {"aweme_id": aweme_id}, page)
            except (EngineError, NeedLogin):
                raise
            except RuntimeError as e:
                raise _listing_error(e, self.logged_in) from None
            aw = (d or {}).get("aweme_detail")
            if not aw:
                fd = (d or {}).get("filter_detail") or {}
                err = fd.get("detail_msg") or fd.get("notice") or err
                if not d and not self.logged_in:
                    raise NeedLogin(f"抖音拒绝了匿名访问该作品：{LOGIN_ACTION}")
        if not aw:
            if re.search(r"不存在|已删除|不可用|仅作者|私密", err or ""):
                raise PermanentError(f"无法获取作品 {aweme_id}: {err}")
            raise _listing_error(RuntimeError(f"无法获取作品 {aweme_id}: {err or '未知原因'}"), self.logged_in)
        author = (aw.get("author") or {})
        folder = user_dir(self.spec, author.get("nickname") or author.get("sec_uid") or "douyin",
                          account=str(author.get("sec_uid") or ""))
        self._queue(aw, folder)

    # ------------------------------------------------------------ profile
    def _profile(self, sec_uid: str):
        o = self.spec.options
        page = f"https://www.douyin.com/user/{sec_uid}"
        self.cl.open(page)
        self._log_account()
        nickname, total = "", None
        try:
            info = self._api("/aweme/v1/web/user/profile/other/", {
                "publish_video_strategy_type": "2", "source": "channel_pc_web", "sec_user_id": sec_uid,
                "personal_center_strategy": "1", "profile_other_record_enable": "1", "land_to": "1"}, page)
            user = (info or {}).get("user") or {}
            nickname, total = user.get("nickname") or "", user.get("aweme_count")
        except (EngineError, NeedLogin):
            raise
        except CaptchaRequired as e:
            raise _listing_error(e, self.logged_in) from None
        except RuntimeError as e:
            self.em.warn(f"获取用户资料失败: {e}")
        if nickname:
            self.em.log(f"用户: {nickname}" + (f"（共 {total} 个作品）" if total is not None else ""))
        folder = user_dir(self.spec, nickname, account=sec_uid) if nickname else None

        limit = o.max_items
        page_count = 35 if self.logged_in else 50
        if limit:
            page_count = min(page_count, max(18, limit))
        cursor, pages = 0, 0
        capped_before = folder is not None and _capped(folder)
        ls = _Listing(limit, self._streak(folder, capped_before))
        self.gate.announce()
        exhausted = False  # the API ended the listing (has_more=0 / empty page) before we were done
        refused = False    # logged in, yet a later page came back empty: login expired or risk control
        try:
            while True:
                try:
                    d = self._api("/aweme/v1/web/aweme/post/", {
                        "sec_user_id": sec_uid, "max_cursor": str(cursor), "locate_query": "false",
                        "show_live_replay_strategy": "1", "need_time_list": "1" if cursor == 0 else "0",
                        "time_list_query": "0", "whale_cut_token": "", "cut_version": "1", "count": str(page_count),
                        "publish_video_strategy_type": "2", "from_user_page": "1"}, page)
                except (EngineError, NeedLogin):
                    raise
                except RuntimeError as e:
                    err = _listing_error(e, self.logged_in)
                    if isinstance(err, LocalError):
                        raise err from e            # v0.12: this machine's problem is no gap of the listing
                    if ls.n_works == 0 or isinstance(err, (NeedLogin, NeedVerify)):
                        raise err from None
                    if isinstance(err, RateLimitedError) or is_browser_crash(err):
                        ls.cut = ls.depth     # risk control / a dead signer page cut the listing here (a round)
                    if isinstance(err, RateLimitedError):
                        self._rate_cut("作品列表被风控截断")      # v0.13: 抖音 cools down before its next task
                    self.em.warn(f"作品列表获取中断（{e}）：已下载的 {ls.n_works} 个作品保留，"
                                 + gap_tail(self.em, folder, ls.cut))
                    ls.incomplete = str(err)
                    break
                pages += 1
                self._capture("aweme_post", d)
                items = (d or {}).get("aweme_list") or []
                if not items:
                    if pages == 1:
                        if total == 0:
                            self.em.log("该用户没有公开作品")
                            return
                        if not d:
                            # an empty 200 body is Douyin's risk-control refusal (see DyClient.get_json)
                            raise RateLimitedError("抖音接口返回空响应（风控），暂时无法获取作品列表，请稍后再试"
                                                   + _retry_tail(self.logged_in))
                        if not self.logged_in:
                            raise NeedLogin(f"抖音拒绝匿名获取该用户的作品列表（可能是私密账号）：{LOGIN_ACTION}")
                        raise TransientError("未获取到作品列表（可能是私密账号、登录已过期或触发了风控）；"
                                             f"如果是登录已过期，{RELOGIN_ACTION}")
                    exhausted = True
                    if total and ls.n_listed >= int(total):
                        break                       # every work listed, the API just ended one page late
                    if self.logged_in:
                        refused = True              # explained after the scroll attempt (_after_api)
                        self.em.log(f"抖音第 {pages} 页作品列表返回为空{_api_note(d)}")
                    elif not self._wants_more(ls, total):
                        self.em.warn(LOGIN_WALL_HINT.format(n=ls.n_listed))   # work count unknown
                        ls.capped = True
                    break
                if folder is None:
                    a0 = items[0].get("author") or {}
                    folder = user_dir(self.spec, a0.get("nickname") or sec_uid, account=sec_uid)
                    # v0.12 review: the folder is known only now (no nickname from the profile): its marker plans
                    # this run before the first work, or the run would end it without looking at the gap
                    capped_before = _capped(folder)
                    ls.streak = self._streak(folder, capped_before)
                self._consume(items, folder, ls, "user")
                self.em.log(f"已获取 {ls.n_works} 个作品" + (f" / {total}" if total else ""))
                if ls.done:
                    break
                cursor = d.get("max_cursor") or 0
                if not d.get("has_more") or not cursor:
                    exhausted = True
                    break
                self.cl.wait(self._page_gap())
            if exhausted and not ls.done and (refused or self._wants_more(ls, total)):
                self._after_api(page, "user", folder, ls, total, refused, account=sec_uid)
        except (NeedLogin, NeedVerify) as e:
            if ls.n_listed:                         # a slider after some works were queued
                finish_listing(self.em, folder, complete=False, reason=str(e))
            raise
        self._close_listing(folder, ls, capped_before)

    def _streak(self, folder, capped_before: bool) -> ExistingStreak:
        """``make_streak`` for a profile (``common.plan_scan`` decides).  After an anonymous listing cut at Douyin's
        limit (a ``cap`` marker, reason ``ANON_CAP_REASON``) a logged-in run scans everything once to fetch the older
        works; another anonymous run keeps the normal incremental stop (it cannot get further anyway) - unless the
        marker records more than the cap: files that failed (``failed``), works 「允许重新下载」 took back
        (``allowed``) or a run the scheduler cut short (``interrupted`` with a ``cap:`` line).  Then it scans what it
        can list once.  A run limited by 「最多 N 条」 / a date range scans that range once (``plan_scan``)."""
        plan = plan_scan(self.spec, self.em, folder, logged_in=self.logged_in)
        if plan.forced:
            limits = limit_text(self.spec.options)
            if self.logged_in and capped_before and _cap_only(IncompleteMarker(folder).read()):
                if limits:
                    # 最多 N 条 / a date range: only that range is scanned; the marker stays (_close_listing)
                    self.em.log(f"上次未登录时只获取到最新的部分作品：本次已登录，但设了{limits}，只完整检查这个范围，"
                                "更早的作品留到下次不加限制的运行补齐")
                else:
                    self.em.log("上次未登录时只获取到最新的部分作品：本次已登录，忽略「只补新内容」做一次完整扫描")
            else:
                self.em.warn(full_scan_note(folder, limits, run_range(self.spec.options)))
        return ExistingStreak(plan.limit, self.em)

    def _close_listing(self, folder, ls: _Listing, capped_before: bool) -> None:
        """``finish_listing`` of a profile. An anonymous listing cut at Douyin's limit is no failure: the task
        is not flagged, only the folder keeps the marker (``cap``, reason ``ANON_CAP_REASON``) so that the next
        logged-in run scans everything.  v0.11: that goes through ``finish_listing`` too, so files that failed in
        such a run keep the marker as ``failed`` (one more scan, then ``gaveup``; the reason still names the cap)
        - also when they failed after this call (the worker's ``settle_listings``).  A listing stopped by
        「最多 N 条」 / a date range (``_Listing.partial``) keeps the marker: only a run that listed everything (or
        reached the anonymous limit) may clear it.  ``cap`` only when this listing ended at the limit; one that a stop
        rule ended before it keeps the known limit (``keep_cap``) and counts as having seen all of its range.  v0.12:
        a listing Douyin cut (``ls.cut``: risk control, the scroll budget, a page that stopped loading) reports
        its depth (common.finish_listing: rounds)."""
        if ls.incomplete:
            finish_listing(self.em, folder, complete=False, reason=ls.incomplete, depth=ls.cut)
        elif not self.logged_in and (ls.capped or (capped_before and ls.done)):
            if folder is not None and not is_dry_run(self.spec):
                finish_listing(self.em, folder, complete=True, cap=ANON_CAP_REASON if ls.capped else "",
                               keep_cap=True, quiet_cap=True, partial=ls.partial)
        else:
            finish_listing(self.em, folder, complete=True, partial=ls.partial)

    # ------------------------------------------------------------ collection (mix)
    def _mix(self, mix_id: str):
        o = self.spec.options
        page = f"https://www.douyin.com/collection/{mix_id}"
        self.cl.open(page)
        self._log_account()
        folder, total = None, None
        cursor = 0
        # a collection is listed by episode (usually oldest first, new episodes come last): the newest-first
        # incremental stop would end every update at the first episodes it already has, so a collection is
        # always paged to its end (one request per 20 episodes); episodes on disk are skipped without a download
        if int(o.stop_on_existing or 0) > 0:
            self.em.log("合集按集数排列（新的一集在最后）：每次都检查全部集数，已下载的直接跳过")
        ls = _Listing(o.max_items, ExistingStreak(0, self.em))
        exhausted = refused = False
        account = ""                              # the author's sec_uid, from the first page
        try:
            while True:
                try:
                    d = self._api("/aweme/v1/web/mix/aweme/", {"mix_id": mix_id, "cursor": str(cursor),
                                                                "count": "20"}, page)
                except (EngineError, NeedLogin):
                    raise
                except RuntimeError as e:
                    err = _listing_error(e, self.logged_in)
                    if isinstance(err, LocalError):
                        raise err from e            # v0.12: this machine's problem is no gap of the listing
                    if ls.n_works == 0 or isinstance(err, (NeedLogin, NeedVerify)):
                        raise err from None
                    if isinstance(err, RateLimitedError):
                        self._rate_cut("合集列表被风控截断")      # v0.13
                    self.em.warn(f"合集列表获取中断（{e}）：已下载的 {ls.n_works} 个作品保留，"
                                 "下次运行将完整扫描以补齐缺口")
                    ls.incomplete = str(err)
                    break
                self._capture("mix_aweme", d)
                items = (d or {}).get("aweme_list") or []
                if not items:
                    if ls.n_listed == 0:
                        if not d:
                            raise RateLimitedError("抖音接口返回空响应（风控），暂时无法获取合集，请稍后再试"
                                                   + _retry_tail(self.logged_in))
                        if not self.logged_in:
                            raise NeedLogin(f"抖音拒绝匿名获取该合集：{LOGIN_ACTION}")
                        raise TransientError("未获取到合集内容（合集可能已删除，或登录已过期、触发了风控）")
                    exhausted = True
                    if self.logged_in and not (total and ls.n_listed >= total):
                        refused = True
                        self.em.log(f"抖音合集后续分页返回为空{_api_note(d)}")
                    break
                if folder is None:
                    a0 = items[0]
                    mi = a0.get("mix_info") or {}
                    mix = mi.get("mix_name") or mix_id
                    author = a0.get("author") or {}
                    nick = author.get("nickname") or "douyin"
                    account = str(author.get("sec_uid") or "")
                    # <author>/<合集 title>, found by the mix id (created now unless dry run)
                    folder = list_folder(self.spec, user_dir(self.spec, nick, account=account), mix, list_id=mix_id,
                                         limit=40)
                    try:
                        total = int((mi.get("statis") or {}).get("updated_to_episode") or 0) or None
                    except (TypeError, ValueError):
                        total = None
                self._consume(items, folder, ls, "mix")
                self.em.log(f"合集已获取 {ls.n_works} 个作品" + (f" / {total}" if total else ""))
                if ls.done:
                    break
                cursor = d.get("cursor") or 0
                if not d.get("has_more") or not cursor:
                    exhausted = True
                    break
                self.cl.wait(self._page_gap())
            if exhausted and not ls.done and (refused or self._wants_more(ls, total)):
                if refused or not self._same_shortfall(folder, ls, total):
                    record = self._scroll_record(ls.n_listed, total, self.logged_in)     # (as the scroll starts)
                    listed = ls.n_listed
                    outcome = self._after_api(page, "mix", folder, ls, total, refused, account=account)
                    # only a scroll that brought nothing is worth remembering: one that did is how new episodes come
                    self._remember_scroll(folder, record, outcome if ls.n_listed == listed else "")
        except (NeedLogin, NeedVerify) as e:
            if ls.n_listed:
                finish_listing(self.em, folder, complete=False, reason=str(e))
            raise
        finish_listing(self.em, folder, complete=not ls.incomplete, reason=ls.incomplete, partial=ls.partial)

    @staticmethod
    def _scroll_record(listed: int, total, logged_in: bool) -> str:
        return f"{1 if logged_in else 0} {int(listed)} {int(total or 0)}"

    def _same_shortfall(self, folder, ls: _Listing, total) -> bool:
        """A 合集 update (「只补新内容」, nothing new among the episodes the API listed) that the API stops short of
        ``total`` exactly as last time, when scrolling the page brought nothing more (``MIX_SCROLL_FILE``, the same
        login state): the hidden browser is not opened again for it (it would only load the page to hit the same
        login wall / end - anonymous: warn on every update).  The reason is still logged.  A 「lite」 record counts only
        in a build without the browser kernel, a login wall only without a login (one the page refused has expired:
        the page is scrolled again, so a new login gets past it and an old one is said again)."""
        if folder is None or int(self.spec.options.stop_on_existing or 0) <= 0 or ls.n_new:
            return False
        try:
            last = (folder / MIX_SCROLL_FILE).read_text("utf-8-sig", errors="replace").split()   # (damaged: no match)
        except OSError:
            return False
        if (len(last) != 4 or " ".join(last[:3]) != self._scroll_record(ls.n_listed, total, self.logged_in)
                or last[3] not in MIX_SCROLL_DONE):
            return False
        if last[3] == "lite" and browser_available():
            return False        # a build without the browser kernel could not scroll: this one can
        if last[3] == "wall" and self.logged_in:
            return False        # the page refused the login this task sent (expired): a new one gets past, else say it
        if last[3] == "lite":
            self.em.log(f"合集接口只返回 {ls.n_listed} 条（共 {total} 集），{LITE_HINT}")
        elif last[3] in ("wall", "idle") and not self.logged_in:
            self.em.log(MIX_WALL_HINT.format(n=ls.n_listed))
        else:
            self.em.log(f"合集接口只返回 {ls.n_listed} 条（共 {total} 集），和上次一样；"
                        "上次页面滚动也没有更多，本次不再滚动（其余可能为私密或已删除；想重新检查可取消勾选「只补新内容」）")
        return True

    def _remember_scroll(self, folder, record: str, outcome) -> None:
        """What the page scroll of this 合集 found after the API's episodes (``record``: ``_scroll_record`` as it
        started; see ``_same_shortfall``): nothing more because of an end / login wall / no browser kernel is
        remembered; anything else (episodes it found, a stop rule, a timeout, a failure) forgets the last record."""
        if folder is None or is_dry_run(self.spec):
            return
        f = folder / MIX_SCROLL_FILE
        try:
            if outcome in MIX_SCROLL_DONE and folder.is_dir():
                f.write_text(f"{record} {outcome}\n", "utf-8")
            else:
                f.unlink(missing_ok=True)
        except OSError:
            pass

    # ------------------------------------------------------------ shared listing logic
    def _consume(self, items: list, folder, ls: _Listing, kind: str) -> None:
        """Queue one page / batch of works, applying max_items, the date filter and the
        incremental streak exactly like a single API page did before."""
        o = self.spec.options
        for aw in items:
            aid = str(aw.get("aweme_id") or "")
            if aid and aid in ls.ids:
                continue  # already listed (API page seen again through the scrolled page)
            if ls.limit and ls.n_works >= ls.limit:
                ls.stop = "limit"
                break
            if aid:
                ls.ids.add(aid)
            ls.n_listed += 1
            if kind == "mix":
                # collections are listed by episode (usually oldest first): filter but never stop paging
                if date_check(_date(aw), o) != 0:
                    ls.n_dated += 1
                    ls.depth.post(None)
                    continue
            else:
                gate = self.gate.check(_date(aw), pinned=bool(aw.get("is_top")), ident=aid)
                if gate == 1:
                    ls.n_dated += 1
                    ls.depth.post(None)
                    continue
                if gate == -1:
                    ls.n_dated += 1
                    ls.depth.post(None)
                    ls.stop = "date"
                    break
            n_files = n_existing = 0
            with guard(self.em, aid):
                n_files, n_existing = self._queue(aw, folder)
            # (v0.12: a work whose files failed in an earlier run is an old one, no new one on top: rounds)
            failed = n_existing < n_files and failed_before(self.em, folder, aid)
            ls.depth.post(ListDepth.had(n_files, n_existing, failed))
            ls.n_works += 1
            if n_files > n_existing:
                ls.n_new += 1
            if ls.streak.update(n_files, n_existing):
                ls.stop = "streak"
                break

    @staticmethod
    def _wants_more(ls: _Listing, total) -> bool:
        """The API listing ended but the profile / collection says there is more and no
        stop rule (max, date, incremental) has fired -> worth scrolling the real page."""
        return bool(total) and ls.n_listed < int(total) and not ls.done

    def _after_api(self, page_url: str, kind: str, folder, ls: _Listing, total, refused: bool,
                   account: str = "") -> str:
        """The API listing ended short of the work count (or, logged in, a later page came back empty):
        scroll the real page for the rest, then say why the listing is still short.  Returns how the scroll ended
        (``_scroll_more``; ``account``: the author's sec_uid for a folder made there)."""
        outcome = self._scroll_more(page_url, kind, folder, ls, total, account=account)
        if outcome in ("stop", "end", "timeout", "failed", "crashed"):
            return outcome  # complete, or _scroll_more already warned and marked the listing incomplete
        got = f"{ls.n_listed}" + (f" / {total}" if total else "")
        if self.logged_in:
            msg = ""
            if outcome == "wall":
                msg = LOGIN_EXPIRED_HINT.format(got=got)
                ls.incomplete = "抖音登录已失效（页面要求登录）"
            elif outcome == "idle" or refused:
                msg = LOGIN_REFUSED_HINT.format(got=got)
                ls.incomplete = "已登录，但抖音没有返回更多作品（登录可能已过期或触发风控）"
                if kind == "user":
                    ls.cut = ls.depth     # the page stops loading here (a round, v0.12)
                # v0.13: as for the risk-control cut, the next 抖音 task does not take the 小号 straight back in
                self._rate_cut("已登录，但抖音没有返回更多作品")
            if msg:
                # the login stopped working half-way: say so as an error too (the task counts as 「需要登录」)
                self.em.warn(msg)
                _signal(self.em, msg, "need_login")
        elif outcome in ("wall", "idle"):
            self.em.warn((MIX_WALL_HINT if kind == "mix" else LOGIN_WALL_HINT).format(n=ls.n_listed))
            ls.capped = True
        return outcome

    def _scroll_more(self, page_url: str, kind: str, folder, ls: _Listing, total, account: str = "") -> str:
        """Load the real page in the hidden browser and scroll it so the page itself requests
        the listing pages the API refused. Never fails the task: whatever the API gave stays.
        ``account``: the author's sec_uid, for the author folder when none was made before (``folder`` None).
        Returns how it ended: "stop" (a stop rule fired), "end" (the page has no more works), "wall"
        (the page wants a login), "idle" (nothing more loaded), "timeout" / "failed" / "crashed" (v0.12: the
        page's render process died; warned, the listing is marked incomplete), "lite" (no browser kernel in this
        build, warned) or "unavailable"
        (no scroll support in the running signer service, warned)."""
        what = "合集" if kind == "mix" else "主页"
        head = f"接口只返回 {ls.n_listed} 条" + (f"（{what}共 {total} 个作品）" if total else "")
        try:
            br = self.cl.browser()
        except BrowserUnavailable:
            self.em.warn(f"{head}，{LITE_HINT}")
            return "lite"
        if not hasattr(br, "list_begin"):
            self.em.warn(f"{head}，当前签名服务无法滚动页面，重启应用后重试")
            return "unavailable"
        self.em.log(f"{head}，改用页面滚动继续加载…")
        t0 = time.monotonic()
        batches = got = 0
        outcome = "failed"
        try:
            batch = br.list_begin(page_url, kind)
            self.logged_in = self.logged_in or bool(getattr(br, "has_login_cookie", False))
            budget = SCROLL_TIMEOUT_LOGIN if self.logged_in else SCROLL_TIMEOUT
            while True:
                self._note_mem(batch.get("mem"))      # v0.13: per batch
                items = [aw for aw in (batch.get("items") or []) if str(aw.get("aweme_id") or "") not in ls.ids]
                if items:
                    if folder is None:
                        a0 = items[0].get("author") or {}
                        folder = user_dir(self.spec, a0.get("nickname") or "douyin",
                                          account=account or str(a0.get("sec_uid") or ""))
                    batches += 1
                    got += len(items)
                    self._consume(items, folder, ls, kind)
                    self.em.log(f"页面滚动第 {batches} 批 +{len(items)} 条，已获取 {ls.n_works} 个作品"
                                + (f" / {total}" if total else ""))
                if ls.done:
                    outcome = "stop"
                    break
                if batch.get("login_wall"):
                    outcome = "wall"          # explained by _after_api (anonymous limit / login expired)
                    break
                if not batch.get("has_more"):
                    rest = int(total) - ls.n_listed if total else 0
                    if batch.get("idle") and not batch.get("end") and (rest > 0 or not total):
                        outcome = "idle"      # scrolled, nothing more came: explained by _after_api
                        break
                    outcome = "end"
                    if batch.get("end") and not got and rest > 0:
                        self.em.log(f"页面显示已没有更多作品，其余 {rest} 个可能为私密或仅好友可见")
                    else:
                        self.em.log(f"页面已没有更多作品，共获取 {ls.n_listed} 个"
                                    + (f"（其余 {rest} 个可能为私密或仅好友可见）" if rest > 0 else ""))
                    break
                if time.monotonic() - t0 >= budget:
                    outcome = "timeout"
                    if kind == "user":
                        ls.cut = ls.depth     # the scroll budget ends the listing here (a round, v0.12)
                    tail = gap_tail(self.em, folder, ls.cut) if kind == "user" else "下次运行将完整扫描以补齐"
                    self.em.warn(f"页面滚动超过 {budget:.0f} 秒，停止继续加载（已获取 {ls.n_listed} 个作品），{tail}")
                    ls.incomplete = f"页面滚动超过 {budget:.0f} 秒"
                    break
                batch = br.list_next()
        except CaptchaRequired as e:
            if self.logged_in:
                raise NeedVerify(CAPTCHA_VERIFY_MSG) from None
            raise NeedLogin(str(e)) from None
        except BrowserCrashed:
            # v0.12: the hidden page's render process died: an interruption (never 「需要登录」 / risk control);
            # v0.13: at this depth, a round like the other cuts (crashing at the same place every time rests)
            tail = ""
            if kind == "user":
                ls.cut = ls.depth
                tail = gap_tail(self.em, folder, ls.cut)
            self.em.warn(f"{BROWSER_CRASHED}（已获取 {ls.n_listed} 个作品）"
                         + ("" if not tail or tail == GAP_TAIL else f"；{tail}"))
            ls.incomplete = BROWSER_CRASHED
            outcome = "crashed"
        except (EngineError, NeedLogin):
            raise
        except Exception as e:  # noqa: BLE001
            self.em.warn(f"页面滚动加载失败（{e}），已下载接口返回的 {ls.n_works} 个作品")
            ls.incomplete = f"页面滚动加载失败: {e}"
            outcome = "failed"
        finally:
            try:
                br.list_end()
            except Exception:  # noqa: BLE001
                pass
        return outcome

    # ------------------------------------------------------------ download queue
    def _queue(self, aw: dict, folder) -> tuple[int, int]:
        """-> (files queued, files that already existed)"""
        o = self.spec.options
        aid = str(aw.get("aweme_id") or "")
        if not aid:
            return 0, 0
        base = safe_name(f"{_date(aw)}_{aid}", 60)
        images = aw.get("images") or []
        hdr = {"Referer": REFERER}
        queued = existing = 0

        def add(url, path, size=None):
            nonlocal queued, existing
            queued += 1
            existing += int(add_media(self.dl, url, path, hdr, size))

        def video(v: dict) -> dict:
            ch = video_choice(v, height_cap(self.spec))
            note_quality(self.em, height_cap(self.spec), ch["q"], ch["best_q"])
            return ch

        if images:
            for n, img in enumerate(images, 1):
                if o.images:
                    u = best_image_url(img)
                    if u:
                        ext = ext_from_url(u, ".jpg").replace(".jpeg", ".jpg")
                        add(u, folder / f"{base}_{n}{ext}")
                if o.videos and isinstance(img.get("video"), dict):  # live photo
                    ch = video(img["video"])
                    if ch["urls"]:
                        add(ch["urls"], folder / f"{base}_{n}_live.mp4", ch["size"])   # same-gear mirrors only
        elif o.videos:
            ch = video(aw.get("video") or {})
            if ch["urls"]:
                # same-gear mirrors only; a failed file stays failed
                add(ch["urls"], folder / f"{base}_1.mp4", ch["size"])
            else:
                self.em.warn(f"作品 {aid} 没有可用的视频地址")

        # the caption only when at least one media file of the work was queued
        if queued and o.captions:
            try:
                author = aw.get("author") or {}
                stats = aw.get("statistics") or {}
                tags = [t.get("hashtag_name") for t in (aw.get("text_extra") or []) if t.get("hashtag_name")]
                write_caption(folder, base, platform="douyin", author=author.get("nickname") or "",
                              date=_date(aw), url=f"https://www.douyin.com/video/{aid}", title="",
                              text=aw.get("desc") or "",
                              extra={"点赞": stats.get("digg_count"), "标签": " ".join(tags)})
            except Exception as e:  # noqa: BLE001  (captions must never break a download)
                self.em.log(f"写入文案失败 {base}: {type(e).__name__}: {e}", "debug")
        return queued, existing
