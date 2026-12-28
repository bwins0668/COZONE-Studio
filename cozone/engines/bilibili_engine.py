"""Bilibili engine.

Listing (UP主 space, 合集/season, 列表/series, favourites) is done with our own
API client because yt-dlp's space extractor is almost always answered with
412/-352 risk control for anonymous users. The client imitates a browser
visitor (``BiliApi.prepare``): buvid3/b_nut from the homepage, buvid4 from finger/spi,
_uuid / buvid_fp / b_lsid like the page scripts, a new buvid3 activated through
gaia-gateway ``ExClimbWuzhi``, bili_ticket, WBI signature + dm_img_* params, and for the
space listing the space page itself plus a matching Origin / Referer and Chrome's
sec-ch-ua / sec-fetch headers.  The visitor identity is kept between tasks (core/visitor.py
via ``make_session``): only missing or expiring parts are fetched again; when B站 refuses a
stored identity everywhere it is forgotten and retried once with a fresh one.  When
``arc/search`` is refused the listing continues with the fallbacks of ``SPACE_SOURCES``
(the 「播放全部」 list ``/x/v2/medialist/resource/list``, then ``recArchivesByKeywords``).
Live A/B (2026-11-02, this machine's IP, anonymous, arc/search of one space): new visitor
without the activation -> 412 "request was banned" (2 of 2); activated but without the space
page or the space Origin -> -352 (3 of 3); everything -> answered once, 412 later (1 of 2);
meanwhile nav / view / card answered every time and the play-all list answered while
arc/search and recArchivesByKeywords were refused (412) for this IP; the dynamic feed answers
anonymous visitors with an empty list, so it is not used.
For every video yt-dlp extracts the info and picks the formats (DASH video + audio);
the two streams are then fetched by ``MediaDownloader`` (several byte ranges in
parallel, CDN mirror switching - Bilibili throttles each connection) and merged
by ffmpeg. Anything that cannot go that way falls back to yt-dlp's own download.

v0.11: the task log names the source that listed the uploads (arc/search, 「播放全部」 or
recArchivesByKeywords); an arc/search listing that ran to its end is compared with its own total
(``page.count``): clearly fewer -> 「列出 N / 共 M」, task incomplete, one more full scan next time.
合集 / 列表 / 收藏夹 folders (``<UP主>/合集_…`` …) get their marker decided by ``finish_listing`` as well, so the
marker the worker leaves after an interrupted run is cleared by the next complete run.  A file that is there or a
work the user deleted is skipped before yt-dlp's own download is ever tried for it (``_fetch_video``; yt-dlp's
own downloads skip deleted works too, see ytdl_runner), and ``.og_done.txt`` (``_Done``) counts a deleted video as
downloaded: updates do not extract it again, and the incremental stop is not pushed further back by it.  A video
with a part skipped by the size cap is not recorded there (a run without the cap fetches that part), nor is
anything in a dry run.  合集 / 列表 are in the UP's own order (new videos usually last): they are always checked to
their end (no incremental stop; recorded videos cost no request).  A run limited by 最多 N 个 / a date range keeps
the folder's marker (``finish_listing(partial=…)``).  An update with 「只补新内容」 of a list that has downloaded videos
does not extract a video again that failed in ``GIVE_UP_ROUNDS`` runs in a row (a rate limit / time-out / 5xx or an
OS error such as a full disk is no failure of the video; a run with a login whose login was not enough counts), or
that needed a login this run does not have (``.og_failed.txt``; a full check does, and so does any run with a
login), and such a list never ends with 「连续多个视频需要登录」 before the videos after the login-only ones.

v0.12: a request that fails on the way (no connection, a name that does not resolve, a time-out) is no risk control:
no new visitor identity, no platform cooldown, the original text stays (a network that is down ends the task as
this machine's problem).  A full scan for a gap (the folder's marker) that risk control blocks deep in the list
records how deep it got before the task fails rate-limited (common.finish_listing rounds): after
``common.STUCK_ROUNDS`` such rounds the updates in between are incremental again and get the new videos.  A 图文 /
动态 / 专栏 link without a video (yt-dlp 「No valid video URL found」 / 「Unsupported URL」) ends with
``UnsupportedError`` (``TEXT_POST_UNSUPPORTED``): no retry, no 「平台多次失败」, no extractor update.

v0.13 图文 (bili_opus.py has the parsers, the ``.og_opus.txt`` ledger and the daily quota): a single 图文 / 动态 link is
downloaded here (pictures, live photos as ``_<n>_live.mp4``, the caption; a shared video through ``_single``; a
forward's original into its author's folder); read/cv links still go to yt-dlp.  The works page and the 动态 page
download the videos and then, once that part ended complete (``Emitter.settled``), the UP主's 图文 as side files
(``Emitter.side``): new ones always, older ones by the quota.  The 图文 page (space/<mid>/upload/opus) as a one-off task
downloads the 图文 only.  ``OG_BILI_OPUS=0`` turns all of it off.

Anonymous quality: up to 1080P (H.264 preferred for compatibility);
1080P60 / 1080P+ / 4K / HDR need a 大会员 account's cookies.
Caps (v0.8): ``options.max_height`` -> yt-dlp ``format_sort`` ``res:N`` (see ytdl_runner: best stream
not above N, else the smallest); ``options.max_file_mb`` -> the DASH formats' ``filesize`` (known from
the playurl API) decides before anything is fetched, Content-Length of each stream as a second check.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import random
import re
import time
import urllib.parse
import uuid
from contextlib import ExitStack
from pathlib import Path
from typing import Callable, Iterator, Optional
from urllib.parse import parse_qs, urlparse, urlunparse

from ..core import visitor
from ..core.errors import EngineError, LocalError
from ..core.events import Emitter
from ..core.models import TaskSpec
from ..core.router import classify
from . import base as _base
from . import bili_opus
from .accounts import account_key, folder_keys, list_folder
from .base import (DEFAULT_UA, Engine, MediaDownloader, TooLarge, add_media, cap_message, date_check, file_exists,
                   is_dry_run, make_session, safe_name, user_dir, write_caption)
from .common import (GIVE_UP_ROUNDS, ListDepth, NeedLogin, PermanentError, RateLimitedError, TransientError,
                     UnsupportedError, check_count, day_str, finish_listing, full_scan_note, limit_text, make_streak,
                     merge_streams, open_gap, plan_scan, request_error, run_range)
from .ytdl_runner import TRANSIENT_RE, YtdlRunner, literal_output_path

API = "https://api.bilibili.com"
# %(og_date)s = Asia/Shanghai day of the video's timestamp (set by YtdlRunner before the template
# is evaluated), the same day _date() gives covers / the date filter -> one prefix per BV
OUTNAME = "%(og_date)s_%(id)s_%(title).60B.%(ext)s"
DONE_FILE = ".og_done.txt"
# videos of a 合集 / 列表 that failed: "<BV id> <runs in a row> <login|error>" (``_Done.given_up`` / ``note_fail``;
# ``login``: it needed a login the run did not have)
FAILED_FILE = ".og_failed.txt"
# an OS error in yt-dlp's message ("unable to write data: [Errno 28] No space left on device", "[WinError 5] …"): this
# computer's trouble, not a failure of the video (``_download_items``)
OS_ERROR_RE = re.compile(r"\[(?:Errno|WinError) -?\d+\]")
CANONICAL_HOSTS = ("bilibili.com",)
# newest-first listings: stop paging after this many consecutive videos older than date_from
# (>1 because a hidden-mode collection's videos are inlined into the space listing unsorted)
OLDER_STREAK = 3
MIXIN = [46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
         33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40,
         61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11,
         36, 20, 34, 44, 52]
RISK_CODES = {-352, -412, -401, -799, -509}
# the anonymous visitor identity (all of them are in core/visitor.VISITOR_COOKIES["bilibili"] except b_lsid,
# which a browser keeps for one page session only)
IDENTITY_COOKIES = ("buvid3", "buvid4", "b_nut", "_uuid", "buvid_fp", "bili_ticket", "bili_ticket_expires", "b_lsid")
TICKET_TTL = 3 * 86400            # GenWebTicket: valid for 3 days
TICKET_MARGIN = 3600              # renewed when it expires within the hour
WEB_ORIGIN = "https://www.bilibili.com"
SPACE_ORIGIN = "https://space.bilibili.com"
RATE_HINT = "稍后会自动重试；如果一直失败，可点工具栏「登录」用小号登录 B站 后再试"
# space listing sources, tried in this order (BiliApi.space_videos): (method suffix, name in the log)
SPACE_SOURCES = (("arc", "arc/search"), ("medialist", "播放全部列表"), ("rec", "recArchivesByKeywords"))


class RiskControl(Exception):
    pass


def close_quietly(obj) -> None:
    fn = getattr(obj, "close", None)
    if callable(fn):
        try:
            fn()
        except Exception:  # noqa: BLE001
            pass


# v0.12: what B站 图文 / 动态 / 专栏 links end with when yt-dlp finds no video in them (opus_flow: BiliBiliDynamicIE
# 「No valid video URL found」, the generic extractor 「Unsupported URL」)
TEXT_POST_UNSUPPORTED = "B站 图文 / 专栏暂不支持下载，未下载任何内容"
_NO_VIDEO_RE = re.compile(r"No valid video URL found|Unsupported URL", re.I)


def is_text_post(url: str) -> bool:
    """A B站 图文 / 动态 / 专栏 link (opus/<id>, t.bilibili.com/<id>, m.bilibili.com/dynamic/<id>, read/cv<id>): it
    holds a video only when the dynamic shares one."""
    try:
        u = urlparse(url if "://" in url else "https://" + url)
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    parts = [p for p in u.path.split("/") if p]
    return host == "t.bilibili.com" or (bool(parts) and parts[0] in ("opus", "dynamic", "read"))


def net_failure(e: BaseException) -> bool:
    """v0.12: a request that failed on the way (no connection, a name that does not resolve, a time-out) - not an
    answer of B站, so no risk control: no new visitor identity, no platform cooldown.  An answer that is not JSON
    (``requests``' JSONDecodeError is an OSError too), a bad status or redirect loop stays risk control, as before."""
    import requests

    if isinstance(e, (requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError)):
        return True
    return isinstance(e, OSError) and not isinstance(e, requests.RequestException)


def _user_cookies(spec: TaskSpec) -> bool:
    """Whether the task sends the user's own cookies (``base.make_session``'s rule: a cookies file that exists
    or a browser to read them from); otherwise the session holds at most a stored visitor identity."""
    c = spec.cookies or {}
    return bool((c.get("file") and os.path.exists(c["file"])) or c.get("browser"))


def _client_hints(ua: str = DEFAULT_UA) -> dict:
    """The sec-ch-ua / sec-fetch headers Chrome sends with the page's API requests (matching ``ua``)."""
    m = re.search(r"Chrome/(\d+)", ua)
    v = m.group(1) if m else "140"
    return {"sec-ch-ua": f'"Chromium";v="{v}", "Not=A?Brand";v="24", "Google Chrome";v="{v}"',
            "sec-ch-ua-mobile": "?0", "sec-ch-ua-platform": '"Windows"',
            "sec-fetch-dest": "empty", "sec-fetch-mode": "cors", "sec-fetch-site": "same-site"}


_PAGE_FETCH = {"sec-fetch-dest": "document", "sec-fetch-mode": "navigate", "sec-fetch-site": "same-site",
               "sec-fetch-user": "?1", "upgrade-insecure-requests": "1"}


def gen_uuid(now: Optional[float] = None) -> str:
    """``_uuid`` cookie like the page script makes it: 8-4-4-4-12 hex + 5 digits of the ms clock + "infoc"."""
    h = uuid.uuid4().hex.upper()
    ms = int((time.time() if now is None else now) * 1000)
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}{ms % 100000:05d}infoc"


def gen_lsid(now: Optional[float] = None) -> str:
    """``b_lsid`` (one per page session): 8 random hex + "_" + the ms clock in hex."""
    ms = int((time.time() if now is None else now) * 1000)
    return f"{uuid.uuid4().hex[:8].upper()}_{ms:X}"


def climb_payload(uuid_value: str, ua: str = DEFAULT_UA, now: Optional[float] = None) -> str:
    """The browser fingerprint report ``ExClimbWuzhi`` expects (keys as the page script sends them; the
    values describe an ordinary Windows Chrome).  Returned as the JSON string of the ``payload`` field."""
    ms = int((time.time() if now is None else now) * 1000)
    rnd = random.Random(uuid_value)               # the same visitor reports the same "device"
    fp = {
        "2673": 0, "5766": 24, "6527": 0, "7003": 1, "807e": 1, "b8ce": ua, "641c": 0, "07a4": "zh-CN",
        "1c57": "not available", "0bd0": 8, "748e": [1920, 1080], "d61f": [1920, 1032], "fc9d": -480,
        "6aa9": "Asia/Shanghai", "75b8": 1, "3b21": 1, "8a1c": 0, "d52f": "not available", "adca": "Win32",
        "80c9": [["PDF Viewer", "Portable Document Format", [["application/pdf", "pdf"], ["text/pdf", "pdf"]]],
                 ["Chrome PDF Viewer", "Portable Document Format", [["application/pdf", "pdf"], ["text/pdf", "pdf"]]]],
        "13ab": base64.b64encode(rnd.randbytes(48)).decode(),
        "bfe9": base64.b64encode(rnd.randbytes(48)).decode(),
        "a3c1": ["extensions:ANGLE_instanced_arrays;EXT_blend_minmax;EXT_color_buffer_half_float",
                 "webgl aliased line width range:[1, 1]", "webgl aliased point size range:[1, 1024]",
                 "webgl alpha bits:8", "webgl antialiasing:yes", "webgl blue bits:8", "webgl depth bits:24"],
        "6bc5": "Google Inc. (NVIDIA)~ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 Direct3D11 vs_5_0 ps_5_0, D3D11)",
        "ed31": 0, "72bd": 0, "097b": 0, "52cd": [0, 0, 0],
        "a658": ["Arial", "Arial Black", "Calibri", "Cambria", "Consolas", "Courier", "Courier New", "Georgia",
                 "Microsoft YaHei", "SimHei", "SimSun", "Tahoma", "Times New Roman", "Verdana"],
        "d02f": f"124.0434{rnd.randint(1000000, 9999999)}",
    }
    payload = {
        "3064": 1, "5062": str(ms), "03bf": urllib.parse.quote(WEB_ORIGIN + "/", safe=""), "39c8": "333.1007.fp.risk",
        "34f1": "", "d402": "", "654a": "", "6e7c": "1920x969", "3c43": fp,
        "54ef": json.dumps({"in_new_ab": True, "ab_version": {}, "ab_split_num": {}}, separators=(",", ":")),
        "8b94": "", "df35": uuid_value, "07a4": "zh-CN", "5f45": None, "db46": 0,
    }
    return json.dumps(payload, separators=(",", ":"))


class ApiError(Exception):
    def __init__(self, code, msg):
        super().__init__(f"{msg} ({code})")
        self.code = code


# ====================================================================== API
class BiliApi:
    def __init__(self, spec: TaskSpec, em: Emitter):
        self.spec, self.em = spec, em
        self.s = make_session(spec, headers={
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Referer": WEB_ORIGIN + "/",
            "Origin": WEB_ORIGIN,
            **_client_hints(),
        })
        self.timeout = spec.options.timeout or 30
        self._wbi_key: Optional[str] = None
        self._ready = False
        self.anonymous = not _user_cookies(spec)
        # a visitor identity kept from an earlier task (core/visitor.py, put into the session by make_session):
        # renewed once (renew_identity) when B站 refuses it
        self.stored = self.anonymous and self._has("buvid3")
        self.activated = False              # ExClimbWuzhi sent for the current buvid3 by this process
        self._space: Optional[str] = None   # mid of the space page this visitor opened (visit_space)
        # v0.11: the last space listing (space_videos): source name, its own total, ran to its end, distinct videos
        self.list_source, self.list_total, self.list_done, self.list_count = "", None, False, 0
        self._src_total = None

    def close(self) -> None:
        close_quietly(getattr(self, "s", None))

    # ---------------------------------------------------------------- setup
    def _has(self, name: str) -> bool:
        return any(c.name == name and c.value for c in self.s.cookies)

    def _cookie(self, name: str) -> str:
        return next((c.value or "" for c in self.s.cookies if c.name == name and c.value), "")

    def _set(self, name: str, value: str, expires: Optional[float] = None) -> None:
        kw = {"domain": ".bilibili.com", "path": "/"}
        if expires:
            kw["expires"] = int(expires)
        self.s.cookies.set(name, value, **kw)

    def _ticket_valid(self, now: float) -> bool:
        if not self._has("bili_ticket"):
            return False
        try:
            return float(self._cookie("bili_ticket_expires")) - now > TICKET_MARGIN
        except ValueError:
            return False

    def prepare(self, force: bool = False) -> None:
        """The anonymous visitor setup of a browser that opened bilibili.com -- only the missing parts (a
        visitor identity kept from an earlier task already has most of them; see the module docstring):
        buvid3 + b_nut (home page), buvid4 (finger/spi), _uuid / buvid_fp / b_lsid (generated like the
        page scripts), the ExClimbWuzhi activation of a new buvid3, and bili_ticket when it is missing or
        expires within the hour.  ``force``: drop the whole identity first (``renew_identity``).
        With the user's own cookies only the missing fingerprint cookies are added, nothing is activated."""
        if self._ready and not force:
            return
        self._ready = True
        if force:
            for c in [c for c in self.s.cookies if c.name in IDENTITY_COOKIES]:
                try:
                    self.s.cookies.clear(c.domain, c.path, c.name)
                except KeyError:
                    pass
            self.activated = False
        fresh = not self._has("buvid3")
        if fresh:
            try:
                self.s.get(WEB_ORIGIN + "/", timeout=self.timeout,
                           headers={"Accept": "text/html,application/xhtml+xml,*/*;q=0.8", "Referer": None,
                                    "Origin": None, **_PAGE_FETCH, "sec-fetch-site": "none"})
            except Exception as e:  # noqa: BLE001
                self.em.log(f"B站首页访问失败: {e}", "debug")
        if not self._has("buvid3") or not self._has("buvid4"):
            try:
                d = self.s.get(f"{API}/x/frontend/finger/spi", timeout=self.timeout).json().get("data") or {}
                if d.get("b_3") and not self._has("buvid3"):
                    self._set("buvid3", d["b_3"], time.time() + 365 * 86400)
                if d.get("b_4") and not self._has("buvid4"):
                    self._set("buvid4", d["b_4"], time.time() + 365 * 86400)
            except Exception as e:  # noqa: BLE001
                self.em.log(f"finger/spi 失败: {e}", "debug")
        now = time.time()
        if not self._has("b_nut") and self._has("buvid3"):
            self._set("b_nut", str(int(now)), now + 365 * 86400)
        if not self._has("_uuid"):
            self._set("_uuid", gen_uuid(now), now + 365 * 86400)
        if not self._has("buvid_fp"):
            self._set("buvid_fp", hashlib.md5(uuid.uuid4().bytes).hexdigest(), now + 365 * 86400)
        if not self._has("b_lsid"):
            self._set("b_lsid", gen_lsid(now))
        if fresh and self.anonymous and self._has("buvid3"):
            self.activate()
        if not self._ticket_valid(now):
            self._ticket()

    def activate(self) -> bool:
        """``ExClimbWuzhi``: report the browser fingerprint for the current buvid3, as the page does for a new
        visitor.  Without it every listing request of a new visitor was answered 412 "request was banned"."""
        try:
            j = self.s.post(f"{API}/x/internal/gaia-gateway/ExClimbWuzhi", timeout=self.timeout,
                            json={"payload": climb_payload(self._cookie("_uuid") or gen_uuid())},
                            headers={"Content-Type": "application/json"}).json()
            self.activated = j.get("code") == 0
            if not self.activated:
                self.em.log(f"B站访客激活未成功: {j.get('message')} ({j.get('code')})", "debug")
        except Exception as e:  # noqa: BLE001
            self.em.log(f"B站访客激活失败: {type(e).__name__}: {e}", "debug")
        return self.activated

    def _ticket(self) -> None:
        """GenWebTicket -> bili_ticket (3 days); its answer also names the WBI key images (no nav request)."""
        try:
            ts = int(time.time())
            sig = hmac.new(b"XgwSnGZ1p", f"ts{ts}".encode(), hashlib.sha256).hexdigest()
            t = self.s.post(f"{API}/bapis/bilibili.api.ticket.v1.Ticket/GenWebTicket",
                            params={"key_id": "ec02", "hexsign": sig, "context[ts]": ts, "csrf": ""},
                            timeout=self.timeout).json()
            if t.get("code") == 0:
                d = t.get("data") or {}
                ttl = int(d.get("ttl") or TICKET_TTL)
                self._set("bili_ticket", d["ticket"], ts + ttl)
                self._set("bili_ticket_expires", str(ts + ttl), ts + ttl)
                nav = d.get("nav") or {}
                if nav.get("img") and nav.get("sub") and not self._wbi_key:
                    self._wbi_key = self._mix_key(nav["img"], nav["sub"])
        except Exception as e:  # noqa: BLE001
            self.em.log(f"bili_ticket 失败: {e}", "debug")

    def visit_space(self, mid: str, tab: str = "upload/video") -> None:
        """Open the UP主's space page once, like a browser does before the page's own listing requests
        (live A/B: an activated visitor that never opened it got -352 from arc/search).  v0.13 ``tab``: the 图文 page
        opens ``upload/opus``."""
        if self._space == mid:
            return
        self._space = mid
        self.prepare()
        try:
            self.s.get(f"{SPACE_ORIGIN}/{mid}/{tab}", timeout=self.timeout,
                       headers={"Accept": "text/html,application/xhtml+xml,*/*;q=0.8", "Referer": WEB_ORIGIN + "/",
                                "Origin": None, **_PAGE_FETCH})
        except Exception as e:  # noqa: BLE001
            self.em.log(f"B站空间页访问失败: {e}", "debug")

    def renew_identity(self) -> bool:
        """B站 refused the visitor identity kept from an earlier task: forget it (core/visitor.py) and set up a
        fresh one; once per task.  False when there is nothing to renew (fresh / the user's own cookies)."""
        if not self.stored:
            return False
        self.stored = False
        self.em.log("B站拒绝了沿用的访客身份，换一个新的访客身份重试", "debug")
        visitor.forget("bilibili", self.s)
        self._wbi_key = None
        self.prepare(force=True)
        space, self._space = self._space, None
        if space:
            self.visit_space(space)
        return True

    @staticmethod
    def _mix_key(img_url: str, sub_url: str) -> str:
        raw = img_url.rsplit("/", 1)[1].split(".")[0] + sub_url.rsplit("/", 1)[1].split(".")[0]
        return "".join(raw[i] for i in MIXIN)[:32]

    def wbi_key(self) -> str:
        if not self._wbi_key:
            try:
                r = self.s.get(f"{API}/x/web-interface/nav", timeout=self.timeout)
                if r.status_code == 412:
                    raise RiskControl("HTTP 412 (nav)")
                j = r.json()
                img = j["data"]["wbi_img"]
                key = self._mix_key(img["img_url"], img["sub_url"])
            except RiskControl:
                raise
            except (KeyError, TypeError, IndexError, ValueError, AttributeError) as e:
                # nav answered without wbi_img: risk control or an API change
                raise RiskControl(f"nav 接口未返回 WBI 密钥 ({type(e).__name__}: {e})") from None
            self._wbi_key = key
        return self._wbi_key

    def sign(self, params: dict) -> dict:
        p = dict(params)
        p["wts"] = int(time.time())
        p = {k: "".join(ch for ch in str(v) if ch not in "!'()*") for k, v in sorted(p.items())}
        q = urllib.parse.urlencode(p, quote_via=urllib.parse.quote)
        p["w_rid"] = hashlib.md5((q + self.wbi_key()).encode()).hexdigest()
        return p

    @staticmethod
    def dm_params() -> dict:
        def b64(x: str) -> str:
            return base64.b64encode(x.encode()).decode()[:-2]
        return {
            "dm_img_list": "[]",
            "dm_img_str": b64("WebGL 1.0 (OpenGL ES 2.0 Chromium)"),
            "dm_cover_img_str": b64("ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 Direct3D11 vs_5_0 "
                                    "ps_5_0, D3D11)Google Inc. (NVIDIA)"),
            "dm_img_inter": json.dumps({
                "ds": [],
                "wh": [random.randint(1000, 7000), random.randint(1000, 7000), random.randint(0, 100)],
                "of": [random.randint(10, 500), random.randint(10, 1000), random.randint(0, 200)],
            }, separators=(",", ":")),
        }

    # ---------------------------------------------------------------- requests
    def get(self, path: str, params: dict, *, wbi: bool = False, dm: bool = False,
            referer: Optional[str] = None, origin: Optional[str] = None, tries: int = 2,
            listing: bool = False, http_errors: bool = False) -> dict:
        """GET api.bilibili.com/<path>; at most ``tries`` (<= 2) attempts - the engine / yt-dlp /
        the scheduler each have their own retry layer, so this one stays thin.  When the first attempt is
        refused by risk control while a stored visitor identity is in use, the second attempt runs with a
        fresh identity (``renew_identity``).  ``listing``: a request of a space-listing source -- a refusal
        is raised at once (``space_videos`` moves on to the next source, and renews the identity only when
        every source refused it); network errors are still retried.  v0.12: a request that failed on the way
        (``net_failure``: no connection, DNS, time-out) is raised as it is after its retry - never as
        ``RiskControl`` (no new visitor identity, no platform cooldown; the original text stays).  v0.13
        ``http_errors``: an HTTP error status other than 412 / 429 is an ``ApiError`` with that status at once (the
        图文 requests: a missing page is no risk control)."""
        self.prepare()
        tries = max(1, min(int(tries), 2))
        headers = {"Referer": referer} if referer else {}
        if origin:
            headers["Origin"] = origin
        last = None
        for attempt in range(tries):
            if self.spec.options.sleep:
                time.sleep(self.spec.options.sleep)
            p = dict(params)
            if dm:
                p.update(self.dm_params())
            try:
                if wbi:
                    p = self.sign(p)             # may raise RiskControl (nav / wbi_img missing)
                r = self.s.get(API + path, params=p, headers=headers, timeout=self.timeout)
                if r.status_code == 412:
                    raise RiskControl("HTTP 412")
                if http_errors and r.status_code >= 400 and r.status_code != 429:
                    raise ApiError(r.status_code, f"HTTP {r.status_code}")
                r.raise_for_status()
                j = r.json()
                code = j.get("code", 0)
                if code in RISK_CODES:
                    raise RiskControl(f"{j.get('message')} ({code})")
                if code != 0:
                    raise ApiError(code, j.get("message") or "error")
                return j.get("data") or {}
            except (RiskControl, ValueError, OSError) as e:
                last = e
                if listing and isinstance(e, RiskControl):
                    raise
                if attempt + 1 < tries:
                    if isinstance(e, RiskControl) and self.renew_identity():
                        continue                 # retried at once, as the new visitor
                    wait = 2.5 * (attempt + 1) + random.random() * 2
                    self.em.log(f"B站接口 {path} 被限制/失败（{e}），{wait:.0f}s 后重试", "debug")
                    time.sleep(wait)
                    if isinstance(e, RiskControl) and attempt == 0 and wbi:
                        self._wbi_key = None
        if isinstance(last, RiskControl):
            raise last
        if net_failure(last):
            raise last                           # v0.12: the network, not B站's risk control
        raise RiskControl(str(last))

    # ---------------------------------------------------------------- endpoints
    def card(self, mid: str) -> dict:
        return self.get("/x/web-interface/card", {"mid": mid}).get("card") or {}

    def view(self, bvid: str = "", aid: str = "") -> dict:
        return self.get("/x/web-interface/view", {"bvid": bvid} if bvid else {"aid": aid})

    def space_videos(self, mid: str, limit: Optional[int]) -> Iterator[dict]:
        """All uploads of an UP主, newest first, as ``{bvid, title, pubdate, pic[, author]}``.

        Sources in order (``SPACE_SOURCES``): ``arc/search`` (what the space page itself uses), then the
        fallbacks.  A source refused by risk control hands over to the next one, which lists from the top
        again; videos already listed are skipped, so the order stays newest first and nothing repeats.
        A visitor identity kept from an earlier task is only given up when *every* source refused it (a
        refusal of one endpoint while another answers says nothing about the identity -- live, arc/search
        and recArchivesByKeywords were refused for this IP while the play-all list answered): then it is
        forgotten and the sources are tried once more with a fresh visitor.
        Raises ``RiskControl`` (the last refusal) only when that failed too.
        v0.11: ``list_source`` names the source that listed, ``list_total`` is its own total (when it tells one)
        and ``list_done`` says the listing ran to its end (not cut by ``limit`` or the consumer)."""
        self.visit_space(mid)
        seen: set[str] = set()
        last: Optional[Exception] = None
        self.list_source, self.list_total, self.list_done, self.list_count = "", None, False, 0
        for _round in range(2):
            for name, source in self._space_sources():
                try:
                    self.list_source, self._src_total = name, None
                    for it in source(mid):
                        bvid = it.get("bvid")
                        if not bvid or bvid in seen:
                            continue
                        seen.add(bvid)
                        self.list_count = len(seen)
                        yield it
                        if limit and len(seen) >= limit:
                            return
                    self.list_total, self.list_done = self._src_total, True
                    return
                except RiskControl as e:
                    last = e
                    self.em.log(f"{name} 被风控（{e}），改用备用接口", "warn")
            if not self.renew_identity():
                break
            self.em.log("所有投稿列表接口都拒绝了沿用的访客身份，换一个新的访客身份再试一次", "warn")
        raise last if last is not None else RiskControl("没有可用的投稿列表接口")

    def _space_sources(self) -> list[tuple[str, Callable[[str], Iterator[dict]]]]:
        return [(name, getattr(self, f"_list_{key}")) for key, name in SPACE_SOURCES]

    def _space_ref(self, mid: str) -> str:
        return f"{SPACE_ORIGIN}/{mid}/upload/video"

    def _list_arc(self, mid: str) -> Iterator[dict]:
        """``/x/space/wbi/arc/search`` (WBI + dm_img_*), 30 per page, as the space page requests it."""
        pn, total = 1, None
        while True:
            d = self.get("/x/space/wbi/arc/search", {
                "mid": mid, "ps": 30, "tid": 0, "pn": pn, "keyword": "", "order": "pubdate",
                "platform": "web", "web_location": "333.1387", "order_avoided": "true",
            }, wbi=True, dm=True, referer=self._space_ref(mid), origin=SPACE_ORIGIN, listing=True)
            total = (d.get("page") or {}).get("count", total)
            self._src_total = total
            vlist = (d.get("list") or {}).get("vlist") or []
            for v in vlist:
                meta = v.get("meta") or {}
                if meta.get("attribute") == 156 and meta.get("id"):
                    # hidden-mode collection: its videos are not listed individually
                    yield from self.season(str(v.get("mid") or mid), str(meta["id"]), None)
                    continue
                yield {"bvid": v.get("bvid"), "title": v.get("title"), "pubdate": v.get("created"),
                       "pic": v.get("pic"), "author": v.get("author")}
            if not vlist or (total is not None and pn * 30 >= total):
                return
            pn += 1
            time.sleep(1.0 + random.random())

    def _list_medialist(self, mid: str) -> Iterator[dict]:
        """``/x/v2/medialist/resource/list`` (the 「播放全部」 list of an UP主's uploads, www.bilibili.com/list/<mid>):
        newest first, 20 per page, the next page continues after the last aid."""
        oid = ""
        while True:
            d = self.get("/x/v2/medialist/resource/list", {
                "mobi_app": "web", "type": 1, "biz_id": mid, "oid": oid, "otype": 2, "ps": 20,
                "direction": "false", "desc": "true", "sort_field": 1, "tid": 0, "with_current": "false",
            }, referer=f"{WEB_ORIGIN}/list/{mid}", origin=WEB_ORIGIN, listing=True)
            self._src_total = d.get("total_count", self._src_total)
            medias = d.get("media_list") or []
            for m in medias:
                if m.get("type") not in (None, 2):
                    continue
                yield {"bvid": m.get("bv_id") or m.get("bvid"), "title": m.get("title"), "pubdate": m.get("pubtime"),
                       "pic": m.get("cover"), "author": (m.get("upper") or {}).get("name")}
            nxt = str((medias[-1] or {}).get("id") or "") if medias else ""
            if not medias or not d.get("has_more") or not nxt or nxt == oid:
                return
            oid = nxt
            time.sleep(1.0 + random.random())

    def _list_rec(self, mid: str) -> Iterator[dict]:
        """``/x/series/recArchivesByKeywords`` (unsigned), 30 per page."""
        pn, total = 1, None
        while True:
            d = self.get("/x/series/recArchivesByKeywords",
                         {"mid": mid, "keywords": "", "ps": 30, "pn": pn, "orderby": "pubdate"},
                         referer=self._space_ref(mid), origin=SPACE_ORIGIN, listing=True)
            total = (d.get("page") or {}).get("total", total)
            self._src_total = total
            arcs = d.get("archives") or []
            for a in arcs:
                yield {"bvid": a.get("bvid"), "title": a.get("title"), "pubdate": a.get("pubdate"), "pic": a.get("pic")}
            if not arcs or (total is not None and pn * 30 >= total):
                return
            pn += 1
            time.sleep(1.0 + random.random())

    def season(self, mid: str, sid: str, limit: Optional[int], meta_out: Optional[dict] = None) -> list:
        out, pn = [], 1
        while True:
            d = self.get("/x/polymer/web-space/seasons_archives_list",
                         {"mid": mid, "season_id": sid, "page_num": pn, "page_size": 30},
                         referer=f"https://space.bilibili.com/{mid}/lists/{sid}?type=season")
            if meta_out is not None and pn == 1:
                meta_out.update(d.get("meta") or {})
            arcs = d.get("archives") or []
            for a in arcs:
                out.append({"bvid": a.get("bvid"), "title": a.get("title"),
                            "pubdate": a.get("pubdate"), "pic": a.get("pic")})
                if limit and len(out) >= limit:
                    return out
            total = (d.get("page") or {}).get("total") or 0
            if not arcs or pn * 30 >= total:
                return out
            pn += 1
            time.sleep(0.8)

    def series(self, mid: str, sid: str, limit: Optional[int], meta_out: Optional[dict] = None) -> list:
        if meta_out is not None:
            try:
                meta_out.update((self.get("/x/series/series", {"series_id": sid}).get("meta")) or {})
            except Exception:  # noqa: BLE001
                pass
        out, pn = [], 1
        while True:
            d = self.get("/x/series/archives", {"mid": mid, "series_id": sid, "pn": pn, "ps": 30,
                                                "sort": "desc"},
                         referer=f"https://space.bilibili.com/{mid}/lists/{sid}?type=series")
            arcs = d.get("archives") or []
            for a in arcs:
                out.append({"bvid": a.get("bvid"), "title": a.get("title"),
                            "pubdate": a.get("pubdate"), "pic": a.get("pic")})
                if limit and len(out) >= limit:
                    return out
            total = (d.get("page") or {}).get("total") or 0
            if not arcs or pn * 30 >= total:
                return out
            pn += 1
            time.sleep(0.8)

    def fav_folders(self, mid: str) -> list:
        d = self.get("/x/v3/fav/folder/created/list-all", {"up_mid": mid})
        return d.get("list") or []

    def favlist(self, fid: str, limit: Optional[int], meta_out: Optional[dict] = None) -> list:
        out, pn = [], 1
        while True:
            try:
                d = self.get("/x/v3/fav/resource/list",
                             {"media_id": fid, "pn": pn, "ps": 20, "platform": "web", "order": "mtime"})
            except ApiError as e:
                if e.code in (-403, 11010, -101):
                    raise NeedLogin("该收藏夹是私密的，需要登录收藏夹所有者的账号（在设置中提供 B站 Cookie）才能下载。") from e
                raise
            if meta_out is not None and pn == 1:
                meta_out.update(d.get("info") or {})
            medias = d.get("medias") or []
            for m in medias:
                if m.get("type") != 2 or m.get("attr") in (1, 9) or m.get("title") == "已失效视频":
                    continue
                out.append({"bvid": m.get("bvid") or m.get("bv_id"), "title": m.get("title"),
                            "pubdate": m.get("pubtime"), "pic": m.get("cover")})
                if limit and len(out) >= limit:
                    return out
            if not d.get("has_more") or not medias:
                return out
            pn += 1
            time.sleep(0.8)

    # ---------------------------------------------------------------- v0.13 图文 (opus)
    def opus_feed(self, mid: str, offset: str = "", page: int = 1, tries: int = 2, listing: bool = False) -> dict:
        """One page of the space's 图文 tab (``opus/feed/space``, WBI as the page signs it): ``items`` newest first,
        ``has_more``, ``offset`` = the cursor of the next page.  ``listing``: a refusal is raised at once (see
        ``get``)."""
        return self.get("/x/polymer/web-dynamic/v1/opus/feed/space", {
            "host_mid": mid, "page": page, "offset": offset or "", "type": "all", "web_location": "333.1387",
        }, wbi=True, referer=f"{SPACE_ORIGIN}/{mid}/upload/opus", origin=SPACE_ORIGIN, tries=tries, listing=listing,
            http_errors=True)

    def opus_detail(self, opus_id: str, tries: int = 2, listing: bool = False) -> dict:
        """One 动态 / 图文 (``web-dynamic/v1/detail``, opus style): ``item`` with its modules (and ``orig``)."""
        return self.get("/x/polymer/web-dynamic/v1/detail", {
            "id": opus_id, "timezone_offset": -480, "platform": "web", "gaia_source": "main_web",
            "features": OPUS_FEATURES, "web_location": "333.1368",
            "x-bili-device-req-json": '{"platform":"web","device":"pc","spmid":"333.1368"}',
        }, wbi=True, referer=f"{WEB_ORIGIN}/opus/{opus_id}", origin=WEB_ORIGIN, tries=tries, listing=listing,
            http_errors=True)

    def opus_page(self, opus_id: str) -> str:
        """The page www.bilibili.com/opus/<id> (its ``window.__INITIAL_STATE__`` holds the whole 图文).  412 /
        a risk-control page -> ``RiskControl``; another HTTP error -> ``ApiError``."""
        self.prepare()
        if self.spec.options.sleep:
            time.sleep(self.spec.options.sleep)
        r = self.s.get(f"{WEB_ORIGIN}/opus/{opus_id}", timeout=self.timeout,
                       headers={"Accept": "text/html,application/xhtml+xml,*/*;q=0.8", "Referer": WEB_ORIGIN + "/",
                                "Origin": None, **_PAGE_FETCH, "sec-fetch-site": "same-origin"})
        if r.status_code == 412:
            raise RiskControl("HTTP 412")
        if r.status_code >= 400:
            raise ApiError(r.status_code, f"HTTP {r.status_code}")
        text = r.text or ""
        if "window._riskdata_" in text and "__INITIAL_STATE__" not in text:
            raise RiskControl("图文页面被风控（_riskdata_）")
        return text


OPUS_FEATURES = ("itemOpusStyle,opusBigCover,onlyfansVote,endFooterHidden,decorationCard,onlyfansAssetsV2,ugcDelete,"
                 "onlyfansQaCard,commentsNewVersion")


# ====================================================================== engine
def _patch_ytdlp_mirrors() -> None:
    """yt-dlp keeps only ``baseUrl`` of every DASH stream. Keep the CDN ``backupUrl``
    list as well (``_og_mirrors`` on the format dict) so a slow node can be switched."""
    try:
        from yt_dlp.extractor.bilibili import BilibiliBaseIE
    except Exception:  # noqa: BLE001
        return
    if getattr(BilibiliBaseIE, "_og_mirrors_patch", False):
        return
    orig = BilibiliBaseIE.extract_formats

    def extract_formats(self, play_info):
        formats = orig(self, play_info)
        try:
            dash = (play_info or {}).get("dash") or {}
            streams = list(dash.get("video") or []) + list(dash.get("audio") or [])
            for k in ("dolby", "flac"):
                a = (dash.get(k) or {}).get("audio")
                streams += a if isinstance(a, list) else ([a] if isinstance(a, dict) else [])
            mirrors = {}
            for s in streams:
                if not isinstance(s, dict):
                    continue
                base = s.get("baseUrl") or s.get("base_url") or s.get("url")
                bak = s.get("backupUrl") or s.get("backup_url") or []
                if base:
                    mirrors[base] = [b for b in bak if isinstance(b, str) and b and b != base]
            for f in formats:
                if f.get("url") in mirrors:
                    f["_og_mirrors"] = mirrors[f["url"]]
        except Exception:  # noqa: BLE001
            pass
        return formats

    BilibiliBaseIE.extract_formats = extract_formats
    BilibiliBaseIE._og_mirrors_patch = True


def _date(ts) -> str:
    """Asia/Shanghai day of a pubdate timestamp (same as the %(og_date)s file prefix)."""
    return day_str(ts)


def _section(url: str) -> str:
    """``router.classify(url).section`` (B站 space links: "opus" / "dynamic" / '')."""
    try:
        return str(classify(url).section or "")
    except Exception:  # noqa: BLE001
        return ""


def canonical_url(url: str) -> str:
    """Rewrite the host of a Bilibili URL to ``www.bilibili.com`` unless it already is a real
    ``*.bilibili.com`` host, so yt-dlp's generic extractor is never pointed at a look-alike."""
    u = urlparse(url if "://" in url else "https://" + url)
    host = (u.hostname or "").lower()
    if host == "bilibili.com" or host.endswith(".bilibili.com"):
        return url
    return urlunparse(("https", "www.bilibili.com", u.path, u.params, u.query, ""))


class _Done:
    """Per-folder record of fully downloaded BV ids -> number of files.

    v0.11: a file the user deleted from the library (``.og_deleted.txt``) counts as there, so an update neither
    extracts a deleted video again (yt-dlp's requests on every update) nor lets it break the run of known videos
    that stops the listing - except in a task that re-downloads deleted works (``base.IGNORE_DELETED``)."""

    def __init__(self, folder: Path):
        self.folder = folder
        self.path = folder / DONE_FILE
        self.data: dict[str, int] = {}
        try:
            for line in self.path.read_text("utf-8").splitlines():
                k, _, n = line.partition(" ")
                if k:
                    self.data[k] = int(n or 1)
        except (OSError, ValueError):
            pass
        self._names: Optional[list[str]] = None
        self._gone: Optional[list[str]] = None
        self._fails: Optional[dict[str, tuple[int, bool]]] = None

    @staticmethod
    def _media(name: str, tag: str) -> bool:
        return (tag in name and not name.endswith((".part", ".part.json", ".tmp", ".ytdl", ".txt", ".temp"))
                and not re.search(r"\.f\d+\.\w+$", name))

    def files_for(self, bvid: str) -> list[Path]:
        if self._names is None:
            try:
                self._names = [p.name for p in self.folder.iterdir() if p.is_file()]
            except OSError:
                self._names = []
        tag = f"_{bvid}"
        return [self.folder / n for n in self._names if self._media(n, tag)]

    def deleted_for(self, bvid: str, have: list[Path]) -> list[Path]:
        """The files of ``bvid`` recorded as deleted to the recycle bin and not in ``have`` (on disk)."""
        if _base.IGNORE_DELETED:
            return []
        if self._gone is None:
            try:
                text = (self.folder / _base.DELETED_FILE).read_text("utf-8-sig", errors="replace")
            except OSError:
                text = ""
            self._gone = [n for n, _ in _base.parse_deleted(text)]
        tag, there = f"_{bvid}", {p.name.casefold() for p in have}
        return [self.folder / n for n in self._gone if self._media(n, tag) and n.casefold() not in there]

    def is_done(self, bvid: str) -> list[Path]:
        n = self.data.get(bvid)
        if not n:
            return []
        files = self.files_for(bvid)
        if len(files) < n:
            files += self.deleted_for(bvid, files)
        return files if len(files) >= n else []

    def add(self, bvid: str, n: int) -> None:
        if n <= 0:
            return
        self.data[bvid] = n
        try:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(f"{bvid} {n}\n")
        except OSError:
            pass
        if bvid in self._failures():
            del self._fails[bvid]
            self._save_failures()

    # -- videos that keep failing (``FAILED_FILE``): a 合集 update does not extract them again and again
    def _failures(self) -> dict:
        if self._fails is None:
            self._fails = {}
            try:
                # (a damaged or re-encoded file must not fail the run: what cannot be read is no record)
                text = (self.folder / FAILED_FILE).read_text("utf-8-sig", errors="replace")
            except OSError:
                text = ""
            for line in text.splitlines():
                parts = line.split()
                if len(parts) == 3 and parts[1].isdecimal():
                    self._fails[parts[0]] = (int(parts[1]), parts[2] == "login")
        return self._fails

    def _save_failures(self) -> None:
        f = self.folder / FAILED_FILE
        try:
            if self._fails:
                f.write_text("".join(f"{k} {n} {'login' if login else 'error'}\n"
                                     for k, (n, login) in self._fails.items()), "utf-8")
            else:
                f.unlink(missing_ok=True)
        except OSError:
            pass

    def note_fail(self, bvid: str, login: bool) -> None:
        """``bvid`` failed in this run (``login``: it needs a login / 大会员 / 充电 and this run had none).  The count
        is of runs in a row that failed the same way."""
        n, was = self._failures().get(bvid, (0, False))
        self._fails[bvid] = (n + 1 if was == bool(login) else 1, bool(login))
        self._save_failures()

    def given_up(self, bvid: str, logged_in: bool) -> bool:
        """An update need not extract ``bvid`` again: it needs a login and this run has none, or it failed otherwise
        (also in a run with a login that was not enough) in ``GIVE_UP_ROUNDS`` runs in a row.  However often runs
        without a login tried it (full checks), a run with one tries it again."""
        n, login = self._failures().get(bvid, (0, False))
        if login:
            return n > 0 and not logged_in
        return n >= GIVE_UP_ROUNDS


_BVID_RE = re.compile(r"_(BV[0-9A-Za-z]{10})")


def list_owner(items: list, partial: bool = False,
               more: Optional[Callable[[], list]] = None) -> Callable[[Path], Optional[bool]]:
    """``accounts.list_folder``'s ``owns`` (v0.12): does an unmarked folder hold this list's videos?  At least half of
    the videos the folder has (``.og_done.txt``, the BV id in its file names) - or of the list's, when it lists fewer
    (最多 N 个) - must be ``items``' (a video can be in a 列表 / 收藏夹 of another folder as well).  ``items`` is the
    listing before the date range (final review folders-4: the videos a dated run selects say nothing about the
    folder); ``partial``: the listing stopped at 最多 N 个 - a folder that shares none of those videos may hold the
    older ones: ``more()`` lists the whole list once (only then, and never for a folder without any video) and that
    decides; None (cannot tell) without ``more`` (final review regr2 folders-4: a cut listing took - and marked for
    good - another list's v0.11 folder its subscription's name named).  When that listing fails (risk control, no
    network ...) the run cannot tell either: an ``EngineError`` (``more``'s own, else TransientError; raised again
    without a new request for every later folder that needs it) - for the folder its subscription's name names it ends
    the run before a folder is taken or made, like a refused listing of the list itself (regr3 folders-4: the hint was
    taken then); the sibling search takes it as "not this folder" (``accounts._sibling_list``, regr4 folders-2)."""
    ids = {str(it.get("bvid")) for it in items or () if it.get("bvid")}
    whole: dict = {}

    def owns(folder: Path) -> Optional[bool]:
        have = set(_Done(Path(folder)).data)
        try:
            have |= {m.group(1) for n in os.listdir(folder) for m in [_BVID_RE.search(n)] if m}
        except OSError:
            pass
        if not have:
            return False                    # (it holds no video at all: nothing to list the whole list for)
        got = ids
        both = len(have & got)
        if not both and partial:
            if more is None:
                return None
            if "err" in whole:
                raise whole["err"]                  # (refused once in this run: not asked again)
            if "ids" not in whole:
                try:
                    whole["ids"] = {str(it.get("bvid")) for it in more() or () if it.get("bvid")}
                except EngineError as e:
                    whole["err"] = e
                    raise
                except Exception as e:  # noqa: BLE001 - (whatever the listing raised) the run cannot tell
                    whole["err"] = TransientError(f"没能完整列出这个列表来确认原来的文件夹（{type(e).__name__}: {e}）")
                    raise whole["err"] from e
            got = whole["ids"]
            both = len(have & got)
        return both > 0 and 2 * both >= min(len(have), len(got))
    return owns


# ====================================================================== v0.13 图文
OPUS_REFERER = {"Referer": "https://www.bilibili.com/"}
OPUS_SKIP_WARN = "图文获取失败（{why}），本次跳过图文，视频照常"
OPUS_LATER = "图文还有更早的，{when}接着补（已补 {n} 篇）"
OPUS_BLOCKED = "这条图文是充电专属 / 仅粉丝可见（{hint}），需要登录 B站 才能下载：请在设置中提供 B站 Cookie"
OPUS_TEXT_ONLY = "这条图文没有图片"
OPUS_MEMBERS = "登录的 B站 账号也没有权限查看（需要给 UP主 充电或关注），以后不再尝试"
# (an UP主 of whom nothing is downloaded yet: his newest 图文 is on record, so what he posts from now on is new)
OPUS_NO_BUDGET = "这个 UP主 以前的图文{when}开始补，新发的图文照常下载"
OPUS_GIVEN_UP_FILES = "有 {n} 篇图文的图片多次下载失败，已放弃（直接粘贴图文链接可以重新下载）"
OPUS_GIVEN_UP_DETAILS = "有 {n} 篇图文多次获取失败，已放弃（直接粘贴图文链接可以重新下载）"
OPUS_GIVEN_UP_LINKS = "已放弃的图文：{links}"          # (after either warning: the links to paste)
OPUS_NOT_COUNTED = "有 {n} 篇图文的图片这次没下载成功（连接中断、被拒绝或服务器出错），不计入失败次数，下次再试"
# v0.13 final review: why the older 图文 wait (the day's quota is shared, first come first served: never 「明天」)
OPUS_DAY_USED = "今天所有 B站 任务共用的补图文额度（每天 {limit} 篇）已用完"
OPUS_DAY_STOPPED = "B站 今天拦过图文请求"
# (v0.13 regression check: the newest come first - while an UP主 posts more than a run asks for between two updates,
# the older ones wait until an update finds fewer: never 「下次」)
OPUS_NEW_LATER = "新发的图文较多：本次先下最新的 {n} 篇，较早的以后接着下"
OPUS_NEW_DAY = "今天所有 B站 任务已请求 {day} 篇新发的图文：本次先下最新的 {n} 篇，较早的以后接着下"
OPUS_LIMITED_LOOKED = "这次只看了最新的 {n} 篇图文，「最多 N 条」/ 日期范围里更早的这次没有看到"
OPUS_LIMITED_CUT = "补图文的额度用完，" + OPUS_LIMITED_LOOKED
NEW_PER_RUN = bili_opus.RUN_DEFAULT     # new 图文 one run asks for (the others stay new: the next update, free)
NEW_WHEN_STOPPED = 10                   # ... while a refusal stopped the day's older 图文, or after NEW_DAY today
NEW_DAY = 300                           # new 图文 all B站 tasks together ask in a day before each run asks fewer
_HTTP_STATUS = re.compile(r"HTTPError: ([0-9]{3})\b")


def _picture_gone(msg: str) -> bool:
    """A picture's failed download is that picture's own trouble: B站's picture host answered that the file is not
    there (an HTTP 4xx such as 404 / 410).  A dropped or timed-out connection, a refusal (403 / 408 / 412 / 429) or a
    server error (5xx) is the network's or the host's - the same for every picture: it never counts toward giving
    the 图文 up."""
    m = _HTTP_STATUS.match(str(msg or ""))
    code = int(m.group(1)) if m else 0
    return 400 <= code < 500 and code not in (403, 408, 412, 429)


def _server_trouble(e: BaseException) -> bool:
    """v0.13 final review: a 图文 request B站's server did not answer - a server error (HTTP 5xx), a refusal (HTTP 403 /
    408) or its overload codes (-500 / -503 / -504): the server's trouble, the same for every 图文 - never counted
    toward giving the 图文 up (as for pictures, ``_picture_gone``)."""
    if not isinstance(e, ApiError):
        return False
    c = _code(e)
    return 500 <= c < 600 or c in (403, 408, -500, -503, -504)


def _legacy_position(folder: Optional[Path], mid: str) -> bool:
    """Whether a backfill position line without a mid (written before v0.13 final) is ``mid``'s: the folder's account
    record names no other B站 account.  A folder two UP主 share: nobody's (each starts his own,
    ``bili_opus.Ledger``)."""
    if folder is None:
        return True
    try:
        keys = folder_keys(folder) or frozenset()
    except OSError:
        return True
    ups = {k for k in keys if k.startswith("bilibili:") and not k.startswith("bilibili:list:")}
    return not ups or ups == {account_key("bilibili", mid)}


class _Changed(Exception):
    """A 图文 endpoint answered in a way the parsers do not know (B站 changed it)."""


def _side(em):
    """``em.side()`` (side files, C2); a test double without it is the emitter itself."""
    side = getattr(em, "side", None)
    return side() if callable(side) else em


class _Seen:
    """The 图文 downloader's emitter: ``em`` (the side emitter) for everything, and what became of every file is kept
    (``got``: path -> (status, message)) - which ones the size cap skipped."""

    def __init__(self, em):
        self._em = em
        self.got: dict[str, tuple[str, str]] = {}

    def file(self, status, path, msg="", dry_run=False, local=False, **_kw):
        self.got[str(path)] = (str(status), str(msg or ""))
        self._em.file(status, path, msg, dry_run=dry_run, local=local)

    def __getattr__(self, name):
        if name == "_em":
            raise AttributeError(name)
        return getattr(self._em, name)


def _code(e: "ApiError") -> int:
    try:
        return int(e.code)
    except (TypeError, ValueError):
        return 0


def _opus_error(e: BaseException, what: str = "图文") -> EngineError:
    """The error of a single 图文 link / the 图文 page whose request failed (``e``)."""
    if isinstance(e, RiskControl):
        return RateLimitedError(f"B站风控暂时拦截了{what}请求（{e}）：{RATE_HINT}。")
    if isinstance(e, (bili_opus.ParseError, _Changed)) or (isinstance(e, ApiError) and e.code == 404):
        return UnsupportedError(f"{what}获取失败（{e}）：B站 的图文接口可能已变化")
    if isinstance(e, ApiError):
        if 500 <= _code(e) < 600 or _code(e) in (-500, -503):
            return TransientError(f"获取{what}失败: {e}")
        return PermanentError(f"{what}不存在、已被删除或仅自己可见（{e}）")
    if isinstance(e, OSError):
        return request_error(e, f"获取 B站{what}失败")
    return TransientError(f"获取{what}失败: {type(e).__name__}: {e}")


class _OpusPhase:
    """The 图文 of one UP主 (``BilibiliEngine._opus_phase``; the module docstring of bili_opus): new 图文 on top first
    (never limited), then the recorded ones that are not complete (by id), then older ones from the backfill position -
    those two by the quota (``take``: at most ``cap`` in this run, ``bili_opus.Quota`` a day).  Every file goes through
    ``em.side()``; the position is kept in ``.og_opus.txt`` only.  A run limited by 「最多 N 条」 / a date range looks
    at that part of the list only and moves no position.  v0.13 integration: an UP主's first run records the top of his
    newest page whatever the quota allows; a detail B站 does not give is that 图文's failure only once the run shows
    that B站 gives details (``_missed``); after the downloads every 图文 laid out is judged by its files
    (``settle``)."""

    def __init__(self, eng: "BilibiliEngine", mid: str, folder: Optional[Path], *, cap: Optional[int],
                 secondary: bool = False):
        self.eng, self.api, self.spec, self.o = eng, eng.api, eng.spec, eng.spec.options
        self.em, self.side = eng.em, _side(eng.em)
        self.mid, self.folder, self.cap, self.secondary = mid, folder, cap, secondary
        self.dry = is_dry_run(self.spec)
        self.ledger = bili_opus.Ledger(folder, dry=self.dry, mid=mid, legacy=_legacy_position(folder, mid))
        self.prior = set(self.ledger.entries)       # the 图文 on record before this run
        self.logged_in = _user_cookies(self.spec)
        try:
            self.cap_mb = max(0, int(getattr(self.o, "max_file_mb", 0) or 0))      # 单个文件大小上限
        except (TypeError, ValueError):
            self.cap_mb = 0
        self.want = (bool(self.o.images), bool(self.o.videos), bool(self.o.captions), self.logged_in, self.cap_mb)
        self.limited = bool(self.o.max_items) or eng._dated()
        # 「只补新内容」 off by the user; the scheduler's one full scan after an interrupted attempt (``rescan``) is the
        # video part's: the 图文 ledger records every 图文 on its own, it has no gap to look for (v0.13 final review)
        self.full = int(self.o.stop_on_existing or 0) <= 0 and not getattr(self.o, "rescan", False)
        self._quota: Optional[bili_opus.Quota] = None
        self.dl: Optional[MediaDownloader] = None
        self._cdn_sess = None
        self.seen: Optional[_Seen] = None
        self.pages: dict[str, bili_opus.FeedPage] = {}
        self.handled: set[str] = set()
        self.taken, self.out_of, self.details = 0, "", 0
        self.fetched = self.failed_n = 0    # details B站 gave / refused to give in this run
        self.server_n = 0                   # ... of those, answers of a server in trouble (``_server_trouble``)
        self.works = self.probed = False    # B站 gives details in this run (one answered, or the probe)
        self.noted = False                  # this run's first answered detail is in the quota file (``Quota.note``)
        self.unjudged: list[tuple[str, BaseException]] = []     # failed before it was known whose trouble it is
        self.failed_ids: set[str] = set()   # the 图文 whose detail failed in this run
        self.counted: set[str] = set()      # ... whose failure counted one more try in this run
        # the new 图文 on top (newest first) and whether more new ones were left unseen (``new_on_top``)
        self.new_ids: list[str] = []
        self.new_asked, self.new_cut, self.new_walked, self.top0 = 0, False, False, ""
        self.new_cap: Optional[int] = None  # new 图文 this run may ask (``new_room``)
        self.new_day = False                # ... fewer: every B站 task together asked NEW_DAY new ones today
        self.looked = 0                     # 图文 a limited run looked at (``limited_walk``)
        self.laid: dict[str, list[tuple[str, str]]] = {}        # 图文 laid out in the UP主's folder: (name, path)
        self.given_up: dict[str, list[str]] = {"files": [], "details": []}     # the ids given up in this run
        self.got = {"new": 0, "old": 0, "retry": 0}
        self.blocked = self.files = 0
        self.more = False                # older 图文 are left that the budget did not allow
        self.walked_end = False

    # ------------------------------------------------------------ requests
    @property
    def quota(self) -> bili_opus.Quota:
        if self._quota is None:
            self._quota = bili_opus.Quota()
        return self._quota

    def take(self) -> bool:
        """One older 图文 more in this run?  (the run's ``cap``, then the day's quota)"""
        if self.cap is not None and self.taken >= self.cap:
            self.out_of = self.out_of or "run"
            return False
        if not self.quota.take():
            self.out_of = "stopped" if self.quota.status()["stopped"] else "day"
            return False
        self.taken += 1
        return True

    def has_budget(self) -> bool:
        """``take`` would grant one now (nothing is taken): no list page is asked for older 图文 that cannot come."""
        if self.cap is not None and self.taken >= self.cap:
            self.out_of = self.out_of or "run"
            return False
        st = self.quota.status()
        if st["stopped"] or st["used"] >= self.quota.limit:
            self.out_of = "stopped" if st["stopped"] else "day"
            return False
        return True

    def new_room(self) -> bool:
        """One more new 图文 in this run?  (free, never behind the quota): ``NEW_PER_RUN`` a run, ``NEW_WHEN_STOPPED``
        while a refusal stopped the day's older 图文 - and (v0.13 regression check) once every B站 task together asked
        ``NEW_DAY`` new ones today: after a long gap many subscriptions together would ask thousands in the first
        batches (each at most a run's share).  The others stay new, for later updates."""
        if self.new_cap is None:
            self.new_cap = NEW_WHEN_STOPPED if self.quota.status()["stopped"] else NEW_PER_RUN
            if self.new_cap > NEW_WHEN_STOPPED and self.quota.new_today() >= NEW_DAY:
                self.new_cap, self.new_day = NEW_WHEN_STOPPED, True
        return self.new_asked < self.new_cap

    def ask_new(self) -> None:
        """A new 图文's detail is asked (``new_room`` said yes): counted for the run and for the day."""
        self.new_asked += 1
        if self.quota.count_new() >= NEW_DAY and self.new_cap is not None and self.new_cap > NEW_WHEN_STOPPED:
            self.new_cap, self.new_day = NEW_WHEN_STOPPED, True

    def page(self, offset: str, n: int) -> bili_opus.FeedPage:
        if offset in self.pages:
            return self.pages[offset]
        if self.pages:
            time.sleep(1.0 + random.random())
        try:
            fp = bili_opus.parse_feed(self.api.opus_feed(self.mid, offset, n, listing=True))
        except ApiError as e:
            raise _Changed(f"图文列表 {e}") from None
        self.pages[offset] = fp
        return fp

    def walk(self, offset: str = ""):
        """The ids of the 图文 list from ``offset`` on, newest first; ``self.walked_end`` once it ran to its end.  A
        page without any 图文 (``items`` empty or null) stops the walk but is never taken for the list's end: the
        end is only recorded from a page that has 图文 (an empty answer is looked at again next time)."""
        self.walked_end, n, seen = False, (2 if offset else 1), {offset}
        while True:
            fp = self.page(offset, n)
            yield from fp.ids
            if not fp.ids:
                return
            if not fp.has_more or not fp.offset or fp.offset in seen:     # (a cursor seen before: never loop)
                self.walked_end = True
                return
            seen.add(fp.offset)
            offset, n = fp.offset, n + 1

    def detail(self, oid: str) -> Optional[bili_opus.Opus]:
        """The 图文 (a 专栏-style one from its page), None when B站 gave none for it - an error code (a 图文 deleted
        since the list was read: 4101131), an HTTP error, an answer the parsers do not know - see ``_missed``.  A
        refusal, the network and this machine's problems are raised.  B站 answered the detail: B站 gives details in
        this run, also when the page of a 专栏-style 图文 then fails - that is this 图文's own trouble (v0.13 final
        review: three such 图文 at the head of a first backfill held every older one back for good)."""
        if self.details:
            time.sleep(max(float(self.o.sleep or 0), 0.8 + random.random()))
        self.details += 1
        try:
            op = bili_opus.parse_detail(self.api.opus_detail(oid, listing=True))
        except (ApiError, bili_opus.ParseError) as e:
            self._missed(oid, e)
            return None
        self.fetched += 1
        self._works()
        if not self.noted:                  # (another UP主's probe may ask it: ``_probe_targets``)
            self.noted = True
            self.quota.note(oid)
        if op.kind == bili_opus.ARTICLE:
            try:
                op = self.eng._opus_article(op)
            except (ApiError, bili_opus.ParseError) as e:
                self._missed(oid, e)
                return None
        op.id = oid
        return op

    def _missed(self, oid: str, e: BaseException) -> None:
        """B站 gave no 图文 for ``oid``.  Once the run shows that B站 gives details (one answered, or ``_probe``), it is
        this 图文's own trouble: counted, tried again by id, given up after ``GIVE_UP_TRIES`` - the phase goes on.
        Until then it is held, uncounted.  The first ``GIVE_UP_TRIES`` details of a run all failing, and the probe too
        (or nothing to probe): B站's trouble (it changed the endpoint - an HTTP 404 of every detail - or answers
        nobody) - ``_Changed``: one warning, no more 图文 this run, nothing counted.  v0.13 final review: a server in
        trouble (``_server_trouble``: 5xx, 403 / 408, 过载保护) never counts - held, tried again next time; after
        ``GIVE_UP_TRIES`` such answers in a run B站 is left alone for the rest of it (``_Changed``)."""
        self.failed_n += 1
        self.failed_ids.add(oid)
        if _server_trouble(e):
            self.ledger.hold(oid)
            self.server_n += 1
            if self.server_n >= bili_opus.GIVE_UP_TRIES or (
                    not self.works and self.failed_n >= bili_opus.GIVE_UP_TRIES and not self._probe()):
                raise _Changed(self._why(e)) from None
            return
        if self.works:
            self._count(oid, e)
            return
        self.ledger.hold(oid)
        self.unjudged.append((oid, e))
        if self.failed_n >= bili_opus.GIVE_UP_TRIES and not self._probe():
            raise _Changed(self._why(e)) from None

    @staticmethod
    def _why(e: BaseException) -> str:
        """The warning's reason: a parser's text names the answer already (「图文详情没有 item」)."""
        text = str(e)
        return text if isinstance(e, bili_opus.ParseError) and text.startswith("图文") else f"图文详情 {text}"

    def _count(self, oid: str, e: BaseException) -> None:
        n = self.ledger.failed(oid)
        self.counted.add(oid)
        if n >= bili_opus.GIVE_UP_TRIES:
            self.given_up["details"].append(oid)
        self.em.log(f"图文 {oid} 获取失败（{e}）"
                    + ("，已放弃" if n >= bili_opus.GIVE_UP_TRIES else f"，下次再试（第 {n} 次）"), "debug")

    def _works(self) -> None:
        """B站 gives details in this run: what failed in it before was those 图文's own trouble (counted now)."""
        self.works = True
        held, self.unjudged = self.unjudged, []
        for oid, e in held:
            self._count(oid, e)

    def _probe_targets(self) -> list[str]:
        """The 图文 the probe asks: one listed now whose detail B站 gave before (surely there) - that one alone; else at
        most three, in this order: the last 图文 whose detail B站 gave any task (``Quota.answered``: also for an UP主
        none of whose own 图文 answers), the newest one on record (it may be gone), one listed now that this run did not
        ask yet (an UP主's first backfill has nothing on record).  v0.13 regression check: one target only failed when
        the 4 newest of an all-new first page failed - every new 图文 of the UP主 waited, each update.  v0.13 light
        check: with two, a stored one deleted since and his deleted newest record left the listed one out - his new 图文
        waited until another B站 task got a detail (the third is asked only after two plain failures: ``_probe``)."""
        listed = sorted({i for fp in self.pages.values() for i in fp.ids} - self.failed_ids, key=int, reverse=True)
        for oid in listed:
            rec = self.ledger.entries.get(oid)
            if rec is not None and rec[0] != "?":
                return [oid]
        fresh = next((i for i in listed if i not in self.handled and not self.ledger.complete(i, *self.want)), "")
        out = [i for i in (self.quota.answered(), self.ledger.answered(skip=self.failed_ids), fresh)
               if i and i not in self.failed_ids]
        return list(dict.fromkeys(out))[:3]

    def _probe(self) -> bool:
        """Every detail asked in this run failed: a 图文 B站 should give (``_probe_targets``, at most three) is asked
        once more - no quota, no file comes of it.  One answers: B站 gives details, the failures were those 图文's own
        (counted; the run goes on).  They fail too (a server in trouble: the first one), or there is none: B站's
        trouble - nothing counted.  Once a run; a refusal / the network is raised as for any 图文 request."""
        if self.works or self.probed:
            return self.works
        self.probed = True
        for oid in self._probe_targets():
            self.em.log(f"图文详情接连获取失败：再试一次图文 {oid}，确认 B站 是否正常", "debug")
            if self.details:
                time.sleep(max(float(self.o.sleep or 0), 0.8 + random.random()))
            self.details += 1
            try:
                bili_opus.parse_detail(self.api.opus_detail(oid, listing=True))
            except (ApiError, bili_opus.ParseError) as e:
                self.em.log(f"图文 {oid} 同样获取失败（{e}）", "debug")
                if _server_trouble(e):
                    break                   # (the same for every 图文: no further target)
                continue
            self._works()
            return True
        self.em.log("图文详情都获取失败：B站 的问题，不计入这些图文的失败次数", "debug")
        return False

    def judge(self) -> None:
        """The walks are over with failed details still held (no detail of this run answered): ``_probe`` once."""
        if self.unjudged and not self.works:
            self._probe()

    # ------------------------------------------------------------ files
    def downloader(self) -> MediaDownloader:
        if self.dl is None:
            self.seen = _Seen(self.side)
            self._cdn_sess = self.eng._cdn_session()
            self.dl = MediaDownloader(self.spec, self.seen, self._cdn_sess)
        return self.dl

    def lay_out(self, op: bili_opus.Opus, folder: Optional[Path] = None) -> int:
        """Queue the files of ``op`` (into ``folder``, default the UP主's) and record it; -> files queued.  Forwarded
        originals (``secondary``) skip what the user deleted before (``base.secondary_deleted``)."""
        folder = folder if folder is not None else self.folder
        ledger = self.ledger if folder == self.folder else bili_opus.Ledger(folder, dry=self.dry)
        if op.kind == bili_opus.BLOCKED:
            ledger.need_login(op.id, op.stem, self.logged_in)
            self.blocked += 1
            return 0
        if op.kind != bili_opus.PICS or folder is None:
            ledger.add(op.id, op.stem, [])
            return 0
        names = bili_opus.file_names(op)
        queued, laid = 0, []
        for code, name, pic in names:
            live = code[0] == "v"
            if not (self.o.videos if live else self.o.images):
                continue
            path = folder / name
            if self.secondary and _base.secondary_deleted(path, self.side):
                continue
            add_media(self.downloader(), pic.live if live else pic.url, path, OPUS_REFERER,
                      None if live else (pic.size or None))
            queued += 1
            laid.append((code, str(path)))
        ledger.add(op.id, op.stem, [code for code, _, _ in names])
        if ledger is self.ledger:
            self.laid[op.id] = laid             # (judged by its files once the downloads ended: ``settle``)
        if queued and self.o.captions and not self.dry and not (
                self.secondary and _base.secondary_deleted(folder / f"{op.stem}.txt", self.side)):
            try:
                write_caption(folder, op.stem, platform=self.spec.platform, author=op.author or op.mid, date=op.day,
                              url=f"https://www.bilibili.com/opus/{op.id}", title=op.title, text=op.text)
            except Exception as e:  # noqa: BLE001  (a caption never breaks a download)
                self.em.log(f"写入图文文案失败 {op.stem}: {type(e).__name__}: {e}", "debug")
        self.files += queued
        return queued

    # ------------------------------------------------------------ the walks
    def handle(self, oid: str, how: str) -> Optional[bool]:
        """One 图文 of the UP主 (``how``: new / old / retry).  True = handled or there already, False = B站 gave no
        detail (tried again later), None = the budget is used up (nothing was asked)."""
        if oid in self.handled:
            return True
        if self.ledger.complete(oid, *self.want):
            self.handled.add(oid)
            return True
        if how != "new" and not self.take():
            return None
        self.handled.add(oid)
        op = self.detail(oid)
        if op is None:
            return False
        self.lay_out(op)
        self.got[how] += 1
        return True

    def newer(self, oid: str) -> bool:
        top = self.ledger.top
        return bool(top) and int(oid) > int(top)

    def run(self) -> None:
        if self.limited:
            self.limited_walk()
        else:
            self.walk_all()
        self.judge()

    def walk_all(self) -> None:
        top0, cursor0, end0 = self.ledger.top, self.ledger.cursor, self.ledger.end
        top, cursor, end = top0, cursor0, end0
        self.top0 = top0
        if not top0:
            # the first 图文 run of an UP主: his newest page whatever the quota allows (one list request, no quota
            # unit), its newest 图文 recorded as the top at once - what he posts from now on is new, never limited,
            # from the next update on; the page's own 图文 come as older ones, newest first, by the quota (the
            # backfill starts from the list's beginning: cursor "-")
            first = self.page("", 1)
            if first.ids:
                top = str(max(int(i) for i in first.ids))
                self.ledger.save_position(cursor, top, end)
        else:
            self.new_on_top(top0)
            top = self._new_top(top0, final=False)
            self.ledger.save_position(cursor, top, end)
        for oid in self.ledger.pending(*self.want):
            if self.newer(oid):
                continue                    # (still new: free - the new 图文 on top of a later update ask it)
            if self.handle(oid, "retry") is None:
                self.more = True
                break
        if end0 and top0 and not self.full:
            return                          # (the list's end was reached before: nothing older to look for)
        if not top:
            return                          # (an UP主 without any 图文 yet records nothing: the top is looked at again)
        if not self.has_budget():
            self.more = True
            return
        # older 图文: from the backfill position (the first run and 「只补新内容」 off: from the top, what is there
        # already costs nothing), by the quota
        start = "" if (self.full or not top0) else cursor0
        last, newest = "", 0
        try:
            for oid in self.walk(start):
                if self.newer(oid):
                    continue                # (handled above)
                if self.handle(oid, "old") is None:
                    self.more = True
                    break
                last, newest = oid, max(newest, int(oid))
        finally:
            if last and (not cursor0 or start == cursor0 or int(last) < int(cursor0)):
                cursor = last
            if newest and (not top or newest > int(top)):
                top = str(newest)
            end = end or (self.walked_end and not self.more and bool(top))
            self.ledger.save_position(cursor, top, end)

    def new_on_top(self, top0: str) -> None:
        """The 图文 newer than ``top0``: the whole first page, further pages only while their last 图文 is still new -
        free, never behind the quota.  v0.13 final review: at most ``NEW_PER_RUN`` details in a run
        (``NEW_WHEN_STOPPED`` while a refusal stopped the day's older 图文), so the 图文 an UP主 posted during a long
        gap (paused, the PC off, a video listing refused for days) come over the next updates, not as thousands of
        details in one batch; the others stay new (``_new_top``).  v0.13 regression check: also fewer a run once every
        B站 task together asked ``NEW_DAY`` today (``new_room``); newest first - while he posts more than that between
        two updates, the older ones wait until an update finds fewer (the log says 「以后」, never 「下次」)."""
        offset, n, seen = "", 1, {""}
        while True:
            fp = self.page(offset, n)
            for oid in fp.ids:
                if int(oid) <= int(top0):
                    continue
                self.new_ids.append(oid)
                if oid in self.handled or self.ledger.complete(oid, *self.want):
                    self.handled.add(oid)
                    continue
                if not self.new_room():
                    continue                # (left for a later update: still new then)
                self.ask_new()
                self.handle(oid, "new")
            if not (fp.ids and int(fp.ids[-1]) > int(top0) and fp.has_more and fp.offset) or fp.offset in seen:
                break
            if not self.new_room():
                self.new_cut = True         # (the next page has new 图文 too: not looked at in this run)
                break
            seen.add(fp.offset)
            offset, n = fp.offset, n + 1
        if self.new_cut or any(oid not in self.handled for oid in self.new_ids):
            self.em.log(OPUS_NEW_DAY.format(day=NEW_DAY, n=self.new_asked) if self.new_day
                        else OPUS_NEW_LATER.format(n=self.new_asked))
        self.new_walked = True

    def _new_top(self, top0: str, final: bool) -> str:
        """The top once the new 图文 on top were handled (v0.13 final review): past every new one this run is done
        with, never past one it is not - left for the next update, a detail that failed, files not downloaded yet: those
        stay new for their retries, free, instead of waiting behind every other UP主's backfill for the shared quota.
        Bounded: a failure of the 图文's own counts (given up after ``GIVE_UP_TRIES``), and ``final`` (the downloads
        ended, ``settle``) lets one go the quota's way that was retried as new already and failed again without
        counting (a server, the network) - one 图文 a host never serves never holds the top."""
        if self.new_cut:
            return top0                     # (newer 图文 than the top were not looked at: all of them stay new)

        def done(oid: str) -> bool:
            if self.ledger.complete(oid, *self.want):
                return True
            if oid not in self.handled or not final:
                return False
            return oid in self.prior and oid not in self.counted
        keep = [int(oid) for oid in self.new_ids if not done(oid)]
        if keep:
            return str(max(int(top0), min(keep) - 1))
        return str(max([int(top0)] + [int(oid) for oid in self.new_ids]))

    def release_top(self) -> None:
        """The downloads ended (``settle`` ran): the top moves past the new 图文 complete now (``_new_top``)."""
        if not self.new_walked or self.dry:
            return
        top = self._new_top(self.top0, final=True)
        if top != self.ledger.top:
            self.ledger.save_position(self.ledger.cursor, top, self.ledger.end)

    def limited_walk(self) -> None:
        """「最多 N 条」 / a date range: the newest N 图文 (in the range), newest first; the backfill position does not
        move.  Newer than every 图文 on record: new, never limited - and an UP主 without a top gets the top of his
        newest page recorded, as on a first run: a subscription of N 图文 without quota yet gets new 图文 free too.
        v0.13 final review: the date of a 图文 outside the range is kept (``Ledger.date``), so a range further back
        than one day's quota is reached over several runs instead of asking the same newer 图文 again every time.
        v0.13 regression check: the new ones are bounded as on top (``new_room``) - past that a new one takes the quota
        like an older one (a refused day stops it); ``looked`` counts the 图文 whose date was known."""
        o, chosen, streak = self.o, 0, 0
        known = self.ledger.top or max(self.ledger.entries, key=int, default="")
        if not self.ledger.top:
            first = self.page("", 1)
            if first.ids:
                self.ledger.save_position(self.ledger.cursor, str(max(int(i) for i in first.ids)), self.ledger.end)

        def new(oid: str) -> bool:
            return bool(known) and int(oid) > int(known)
        for oid in self.walk(""):
            if o.max_items and chosen >= o.max_items:
                break
            rec = self.ledger.entries.get(oid)
            dated = self.ledger.dated.get(oid) if rec is None else None
            if rec and self.ledger.complete(oid, *self.want):
                if rec[0] == "?":
                    continue                # (given up: its date is not known either)
                dc = date_check(rec[0][:8], o)
            elif dated and date_check(dated[:8], o) != 0:
                dc = date_check(dated[:8], o)       # (its date is known: outside the range, nothing to ask)
            else:
                if oid in self.handled:
                    continue
                free = new(oid) and self.new_room()
                if not free and not self.take():
                    self.more = True
                    break
                if free:
                    self.ask_new()
                self.handled.add(oid)
                op = self.detail(oid)
                if op is None:
                    continue
                dc = date_check(op.day, o)
                if dc == 0:
                    self.lay_out(op)
                    self.got["new" if new(oid) else "old"] += 1
                elif rec is None:
                    self.ledger.date(oid, op.stem)  # (the next run of a range checks it without a request)
            self.looked += 1
            if dc == 0:
                chosen += 1
            if dc < 0:
                streak += 1
                if streak >= OLDER_STREAK:
                    self.em.log("日期过滤：已到达早于起始日期的图文，停止获取图文列表")
                    break
            else:
                streak = 0

    def wait(self) -> None:
        if self.dl is not None:
            self.dl.wait()

    def close(self) -> None:
        dl, self.dl = self.dl, None
        sess, self._cdn_sess = self._cdn_sess, None
        close_quietly(dl)
        close_quietly(sess)

    def report(self) -> None:
        got = self.got
        n = sum(got.values())
        if n:
            parts = [f"{k} {got[key]} 篇" for k, key in (("新", "new"), ("补旧", "old"), ("重试", "retry")) if got[key]]
            self.em.log(f"图文：本次 {n} 篇（{'，'.join(parts)}），{self.files} 个文件 → {self.folder}")
        else:
            self.em.log("图文：没有要下载的新图文", "debug")
        if self.blocked:
            self.em.warn(f"有 {self.blocked} 篇图文是充电专属 / 仅粉丝可见，"
                         + (OPUS_MEMBERS if self.logged_in else "需要登录 B站 才能下载"))
        for what, text in (("files", OPUS_GIVEN_UP_FILES), ("details", OPUS_GIVEN_UP_DETAILS)):
            ids = self.given_up[what]
            if ids:
                self.em.warn(text.format(n=len(ids)))
                links = " ".join(f"https://www.bilibili.com/opus/{oid}" for oid in ids[:10])
                self.em.log(OPUS_GIVEN_UP_LINKS.format(links=links + (f" 等 {len(ids)} 篇" if len(ids) > 10 else "")))
        if self.more and self.out_of:
            if self.limited:                # (it never goes on: say how far it got - v0.13 final review)
                self.em.log(f"{OPUS_DAY_STOPPED}：" + OPUS_LIMITED_LOOKED.format(n=self.looked)
                            if self.out_of == "stopped" else OPUS_LIMITED_CUT.format(n=self.looked))
                return
            done = sum(1 for s, _ in self.ledger.entries.values() if s != "?")
            if self.out_of == "run":
                self.em.log(OPUS_LATER.format(when="下次更新", n=done) if done
                            else OPUS_NO_BUDGET.format(when="下次更新"))
                return
            # the day's quota: shared by every B站 task, first come first served - never 「明天」 (v0.13 final review)
            why = OPUS_DAY_STOPPED if self.out_of == "stopped" else OPUS_DAY_USED.format(limit=self.quota.limit)
            self.em.log(f"{why}：" + (OPUS_LATER.format(when="以后", n=done) if done
                                     else OPUS_NO_BUDGET.format(when="以后")))

    def settle(self) -> None:
        """The run's downloads have ended (``wait`` returned: the task was not stopped by this machine - a full disk,
        the network down - nor cancelled / paused / ended by the watchdog or the exit, which end the worker before
        this): every 图文 laid out in this run is judged by its files on disk (``Ledger.tried``).  A file the size cap
        skipped is recorded so: done while such a cap stays, as a video's part the cap skipped (a run without it
        fetches the file).  A 图文 still incomplete (a picture that failed) counts one more update; after
        ``GIVE_UP_TRIES`` in a row it is given up - no request, no quota any more, said once (a pasted link still
        downloads it).  Only a failure that is the picture's own counts (``_picture_gone``): a dropped connection, a
        refusal or a server error of the picture host - the same for every picture - leaves the count as it is.  A dry
        run judges nothing."""
        if self.dry or not self.laid:
            return
        capmsg = cap_message(self.spec)
        got = self.seen.got if self.seen is not None else {}
        held = 0
        for oid, laid in self.laid.items():
            capped = {code for code, path in laid if got.get(path) == ("skip", capmsg)}
            own = all(_picture_gone(got[path][1]) for _, path in laid if got.get(path, ("",))[0] == "fail")
            n = self.ledger.tried(oid, capped, self.cap_mb, *self.want[:3], count=own)
            if own and n > 0:
                self.counted.add(oid)
            if own and n == bili_opus.GIVE_UP_TRIES:
                self.given_up["files"].append(oid)
            elif not own and not self.ledger.complete(oid, *self.want):
                held += 1
        if held:
            self.em.log(OPUS_NOT_COUNTED.format(n=held), "debug")


class BilibiliEngine(Engine):
    name = "bilibili"

    def run(self, spec: TaskSpec, em: Emitter) -> None:
        self.spec, self.em = spec, em
        self._dl: Optional[MediaDownloader] = None
        self._cdn_sessions: list = []
        self.api: Optional[BiliApi] = None
        o = spec.options
        if not o.videos and not o.images:
            em.warn("视频和图片都未勾选，B站没有可下载的内容")
            return
        self.api = BiliApi(spec, em)
        try:
            if not spec.cookies:
                em.log("B站未登录模式：最高 1080P；1080P60/4K/HDR 及付费/大会员内容需要提供 Cookie")

            url = spec.url.strip()
            u = urlparse(url if "://" in url else "https://" + url)
            host = (u.hostname or "").lower()
            parts = [p for p in u.path.split("/") if p]
            q = parse_qs(u.query)

            if host.startswith("space.") and parts and parts[0].isdigit():
                mid = parts[0]
                sub = parts[1] if len(parts) > 1 else ""
                if "fid" in q or sub == "favlist":
                    return self._favlist(mid, (q.get("fid") or [""])[0])
                if sub == "lists" and len(parts) > 2:
                    typ = (q.get("type") or ["season"])[0]
                    return self._season(mid, parts[2], series=(typ == "series"))
                if sub == "channel" and len(parts) > 2 and "sid" in q:
                    return self._season(mid, q["sid"][0], series=parts[2].startswith("series"))
                if _section(url) == "opus":         # v0.13: the 图文 page - a one-off task downloads the 图文 only
                    return self._opus_only(mid)
                return self._profile(mid)           # (the works page and the 动态 page: videos, then the 图文)
            if parts and parts[0] == "medialist" and len(parts) > 2 and parts[2].startswith("ml"):
                return self._favlist("", parts[2][2:])
            if parts and parts[0] == "video" and len(parts) > 1:
                return self._single(parts[1], q)
            m = re.search(r"/video/((?:BV|bv)[0-9A-Za-z]{10}|av\d+)", url)
            if m:
                return self._single(m.group(1), q)
            if parts and parts[0] == "bangumi":
                return self._generic(url, "番剧", "bangumi")
            oid = bili_opus.link_id(url)            # v0.13: one 图文 / 动态
            if oid and not bili_opus.switched_off():
                return self._opus_link(oid, url)
            # list/<mid>?sid=..., festival, ... -> let yt-dlp try
            return self._generic(url, "其他", "other")
        finally:
            self._close_resources()

    def _close_resources(self) -> None:
        dl, self._dl = getattr(self, "_dl", None), None
        close_quietly(dl)
        cdn_sessions = list(self.__dict__.get("_cdn_sessions") or ())
        if "_cdn_sessions" in self.__dict__:
            self._cdn_sessions.clear()
        for sess in cdn_sessions:
            close_quietly(sess)
        close_quietly(getattr(self, "api", None))

    # ------------------------------------------------------------ helpers
    def _dated(self) -> bool:
        return bool(self.spec.options.date_from or self.spec.options.date_to)

    def _select(self, items, *, stop_on_older: bool) -> list:
        """Apply the date range (and max_items) to a listing of {bvid, pubdate, ...}.

        ``stop_on_older``: the listing is newest-first, so stop consuming it after
        OLDER_STREAK consecutive videos older than date_from. Otherwise (favourites
        are ordered by the time they were saved) just filter.
        """
        o = self.spec.options
        if not self._dated():
            return list(items)
        self.em.log(f"日期过滤: {o.date_from or '…'} ~ {o.date_to or '…'}")
        out, newer, older, streak = [], 0, 0, 0
        for it in items:
            dc = date_check(_date(it.get("pubdate")), o)
            if dc == 0:
                streak = 0
                out.append(it)
                if o.max_items and len(out) >= o.max_items:
                    break
            elif dc > 0:
                newer += 1
                streak = 0
            else:
                older += 1
                streak += 1
                if stop_on_older and streak >= OLDER_STREAK:
                    self.em.log("日期过滤：已到达早于起始日期的视频，停止获取列表")
                    break
        if newer or older:
            self.em.log(f"日期过滤：跳过 {newer} 个晚于、{older} 个早于范围的视频，保留 {len(out)} 个")
        return out

    def _caption(self, info: dict) -> None:
        """YtdlRunner caption hook: <media stem>.txt from the yt-dlp info dict."""
        path = info.get("filepath") or info.get("_filename")
        if not path:
            return
        p = Path(path)
        tags = info.get("tags") or []
        extra = {}
        if isinstance(tags, list) and tags:
            extra["标签"] = ", ".join(str(t) for t in tags[:20])
        if info.get("duration"):
            extra["时长"] = f"{int(info['duration']) // 60}:{int(info['duration']) % 60:02d}"
        write_caption(p.parent, p.stem, platform=self.spec.platform,
                      author=info.get("uploader") or info.get("channel") or "",
                      date=str(info.get("upload_date") or ""),
                      url=info.get("webpage_url") or f"https://www.bilibili.com/video/{info.get('id', '')}",
                      title=info.get("title") or "", text=info.get("description") or "", extra=extra)

    def _runner(self, folder: Path, playlistend: Optional[int] = None,
                date_filter: bool = False) -> YtdlRunner:
        _patch_ytdlp_mirrors()
        r = YtdlRunner(self.spec, self.em, str(folder / OUTNAME), playlistend=playlistend,
                       caption_hook=self._caption if self.spec.options.captions else None,
                       date_filter=date_filter,
                       extra_opts={
            "format": "bv*+ba/b",
            # highest resolution/fps, H.264 preferred over HEVC/AV1 for compatibility
            "format_sort": ["res", "vcodec:h264", "fps"],
            # yt-dlp only extracts here (the streams go through MediaDownloader): one attempt per
            # level, the engine falls back to yt-dlp's own download and the scheduler retries
            "extractor_retries": 1,
            "retries": 1,
            "fragment_retries": 1,
            "http_headers": {"Referer": "https://www.bilibili.com/"},
            # Bilibili's CDN throttles a long-running connection to ~100 KB/s
            # after an initial burst; fresh 4 MB range requests keep the burst
            # speed (measured 1-6 MB/s vs 0.1 MB/s).
            "http_chunk_size": 4 * 1024 * 1024,
        })
        # share the anonymous fingerprint cookies with yt-dlp
        if self.api._ready:
            for c in self.api.s.cookies:
                if c.name in IDENTITY_COOKIES:
                    try:
                        r.ydl.cookiejar.set_cookie(c)
                    except Exception:  # noqa: BLE001
                        pass
        return r

    def _covers(self, folder: Path, items: list) -> None:
        dl = MediaDownloader(self.spec, self.em, self.api.s)
        try:
            try:
                for it in items:
                    pic = it.get("pic") or ""
                    if not pic:
                        continue
                    if pic.startswith("//"):
                        pic = "https:" + pic
                    pic = pic.replace("http://", "https://", 1)
                    name = f"{_date(it.get('pubdate'))}_{it['bvid']}_{safe_name(it.get('title') or '', 50)}.jpg"
                    dl.add(pic, folder / name, headers={"Referer": "https://www.bilibili.com/"})
            finally:
                dl.wait()
        finally:
            close_quietly(dl)

    def _download_items(self, folder: Path, items: list, stop_after: Optional[int] = None,
                        track_failed: bool = False) -> None:
        """``stop_after``: the incremental limit already decided by the caller (``None`` = ask make_streak).
        ``track_failed`` (a 合集 / 列表, checked to its end every time): failed videos are recorded, and an update with
        「只补新内容」 does not extract one again that keeps failing or needs a login this run lacks (``_Done``)."""
        em = self.em
        if not items:
            em.warn("没有找到任何视频")
            return
        em.log(f"共 {len(items)} 个视频 → {folder}")
        if not self.spec.options.videos:          # images only -> covers
            em.log("仅图片模式：下载视频封面")
            self._covers(folder, items)
            return
        done = _Done(folder)
        login_fail = 0
        # a video of this list is downloaded already: no login wall (a 合集 / 列表 knows before its first video: the UP
        # may have put login-only ones before the downloaded ones).  A list with nothing downloaded yet tries every
        # video, and one needing a login after another is 「需要登录」
        found_done = track_failed and any(done.is_done(it["bvid"]) for it in items)
        given_up: list[str] = []
        logged_in = bool(_user_cookies(self.spec))
        skip_failed = found_done and int(self.spec.options.stop_on_existing or 0) > 0
        if stop_after is None:
            stop_after = make_streak(self.spec, em, folder).limit   # 0 while an incomplete marker is set
        streak = 0
        with ExitStack() as stack:
            yr = None                             # yt-dlp is only set up once a video needs downloading
            for i, it in enumerate(items, 1):
                bvid = it["bvid"]
                files = done.is_done(bvid)
                if files:
                    for p in files:
                        em.add_total(1)
                        em.file("skip", str(p), "已下载过")
                    found_done = True
                    streak += 1
                    if stop_after and streak >= stop_after:
                        if i < len(items):        # (a listing cut by _until_known already said so)
                            em.log(f"增量更新：连续 {streak} 个视频都已下载过，跳过剩余 {len(items) - i} 个"
                                   "（想完整检查可取消勾选「只补新内容」）")
                        break
                    continue
                streak = 0
                if skip_failed and done.given_up(bvid, logged_in):
                    given_up.append(bvid)
                    continue
                if yr is None:
                    yr = stack.enter_context(self._runner(folder))
                em.log(f"[{i}/{len(items)}] {bvid} {it.get('title') or ''}")
                before, capped = yr.ok + yr.skip, getattr(yr, "capped", 0)
                yr.login_problem = False
                yr.last_error = ""                    # (this video's own error, see note_fail below)
                good = self._grab(yr, f"https://www.bilibili.com/video/{bvid}")
                got = yr.ok + yr.skip - before
                if good and got:
                    # a part skipped by the size cap is not on disk: such a video is not fully downloaded (a later
                    # run without the cap must fetch it); a dry run records nothing
                    if getattr(yr, "capped", 0) == capped and not is_dry_run(self.spec):
                        done.add(bvid, got)
                    login_fail = 0
                elif yr.login_problem and not got:
                    login_fail += 1
                if track_failed and not good and not is_dry_run(self.spec):
                    login = bool(yr.login_problem and not got)
                    # risk control (412 / -352), a time-out or 5xx, or an OS error (a full disk, a file it may not
                    # write) says nothing about the video: no failed run of it
                    err = yr.last_error or ""
                    if login or not (TRANSIENT_RE.search(err) or OS_ERROR_RE.search(err)):
                        done.note_fail(bvid, login=login and not logged_in)
                # nothing of this list could be downloaded: a login wall (a list with videos already downloaded goes
                # on - the new videos after the login-only ones must not be dropped)
                if login_fail >= 5 and (yr.ok + yr.skip) == 0 and not found_done:
                    raise NeedLogin("连续多个视频需要登录才能下载（大会员/充电专属等），请在设置中提供 B站 Cookie。")
                if i < len(items):
                    time.sleep(max(self.spec.options.sleep, 0.8 + random.random()))
        if given_up:
            shown = "、".join(given_up[:10]) + (f" 等 {len(given_up)} 个" if len(given_up) > 10 else "")
            em.log(f"跳过 {len(given_up)} 个之前多次下载失败（或需要登录）的视频：{shown}"
                   "（想重新尝试可取消勾选「只补新内容」）")

    # ------------------------------------------------------------ direct download
    def _downloader(self) -> MediaDownloader:
        if getattr(self, "_dl", None) is None:
            self._dl = MediaDownloader(self.spec, self.em, self._cdn_session())
        return self._dl

    def _cdn_session(self):
        s = make_session(self.spec)
        if not _user_cookies(self.spec):
            # the CDN needs no cookies; an anonymous session would otherwise carry (and at exit save back)
            # the visitor identity as it was when the task started, over the API session's newer one
            s.cookies.clear()
        self.__dict__.setdefault("_cdn_sessions", []).append(s)
        return s

    def _grab(self, yr: YtdlRunner, url: str, playlistend: Optional[int] = None) -> bool:
        """Download one video URL (a single video or every P of a multi-part video).

        yt-dlp extracts the info and picks the formats; the chosen video/audio streams
        are fetched by ``MediaDownloader`` (chunked, CDN mirrors) and merged by ffmpeg
        into the file name yt-dlp would have produced. Accounting (``em.add_total`` /
        ``em.file`` / captions) goes through the runner's hooks, so it is identical to
        yt-dlp's own download, which is also the fallback for anything that fails.
        Returns True when nothing failed.
        """
        try:
            raw = yr.ydl.extract_info(url, download=False, process=False)
        except Exception as e:  # noqa: BLE001
            self.em.log(f"解析视频信息失败（{type(e).__name__}: {e}），改用 yt-dlp 下载", "debug")
            raw = None
        if not raw:
            return yr.download(url)              # same errors / accounting as before
        typ = raw.get("_type") or "video"
        if typ == "playlist":                    # 多P: one entry per part, handled in order
            try:
                entries = list(raw.get("entries") or [])
            except Exception:  # noqa: BLE001
                entries = []
            if playlistend:
                entries = entries[:playlistend]
            if not entries:
                return yr.download(url)
            good = True
            for e in entries:
                good = self._grab_entry(yr, e, e.get("url") or url) and good
            return good
        if typ in ("video", "url", "url_transparent"):
            return self._grab_entry(yr, raw, url)
        return yr.download(url)                  # multi_video (legacy flv parts) etc.

    def _grab_entry(self, yr: YtdlRunner, entry: dict, url: str) -> bool:
        try:
            info = yr.ydl.process_ie_result(entry, download=False)   # announces the video
        except Exception as e:  # noqa: BLE001
            self.em.log(f"处理视频信息失败（{type(e).__name__}: {e}），改用 yt-dlp 下载", "debug")
            info = None
        if not info or info.get("_type") not in (None, "video"):
            return yr.download(url)
        try:
            self._fetch_video(yr, info)
            return True
        except TooLarge as e:                    # a stream's Content-Length is over max_file_mb
            yr.report_capped(info, yr.ydl.prepare_filename(info), str(e))
            return True
        except Exception as e:  # noqa: BLE001
            self.em.log(f"{info.get('id') or url}: 直连下载失败（{type(e).__name__}: {e}），改用 yt-dlp 下载", "warn")
            return yr.download(url)

    def _fetch_video(self, yr: YtdlRunner, info: dict) -> None:
        """Fetch the selected formats of one processed info dict and merge them."""
        fmts = info.get("requested_formats") or [info]
        # the target name first: a file that is there - or a work the user deleted from the library - is
        # reported as skipped before any stream is looked at (no fallback to yt-dlp's own download for it)
        final = Path(yr.ydl.prepare_filename(info))
        if file_exists(final):
            yr.report(info, final, downloaded=False)         # "skip"
            return
        for f in fmts:
            if (not f.get("url") or f.get("fragments")
                    or (f.get("protocol") or "https") not in ("http", "https")):
                raise RuntimeError("流地址不支持直连下载")
        yr.note_quality(info)                                # 「画质上限 …」 once per task
        capped = yr.capped_by_size(info)                     # format filesize over max_file_mb
        if capped:
            yr.report_capped(info, final, capped)
            return
        if getattr(self.spec.options, "dry_run", False):
            if yr.max_bytes:                                 # same decision as the real run: probe the streams
                dl, total = self._downloader(), 0
                for f in fmts:
                    hdr = dict(f.get("http_headers") or info.get("http_headers") or {})
                    hdr.setdefault("Referer", "https://www.bilibili.com/")
                    n = dl.probe_size([f["url"]] + [u for u in (f.get("_og_mirrors") or []) if u], hdr)
                    total = total + n if (n and total is not None) else None
                if dl.too_big(total):
                    yr.report_capped(info, final, cap_message(self.spec))
                    return
            yr.report(info, final, downloaded=True)          # "ok" + dry-run: nothing fetched / merged
            return
        ffmpeg = self.spec.ffmpeg if self.spec.ffmpeg and os.path.exists(self.spec.ffmpeg) else None
        if len(fmts) > 1 and not ffmpeg:
            raise RuntimeError("缺少 ffmpeg，无法合并音视频")
        final.parent.mkdir(parents=True, exist_ok=True)
        dl = self._downloader()
        tmps, futs = [], []
        for f in fmts:
            tmp = final.with_name(f"{final.stem}.f{f.get('format_id') or 'x'}.{f.get('ext') or 'm4s'}")
            urls = [f["url"]] + [u for u in (f.get("_og_mirrors") or []) if u]
            hdr = dict(f.get("http_headers") or info.get("http_headers") or {})
            hdr.setdefault("Referer", "https://www.bilibili.com/")
            tmps.append(tmp)
            futs.append(dl.pool.submit(dl.fetch, urls, tmp, hdr))
        try:
            errors = []
            for fut in futs:                     # wait for all before touching the temp files
                try:
                    fut.result()
                except Exception as e:  # noqa: BLE001
                    errors.append(e)
            if errors:
                raise next((e for e in errors if isinstance(e, TooLarge)), errors[0])
            if len(tmps) == 1 and tmps[0].suffix.lower() == final.suffix.lower():
                from ..core import durable

                durable._replace(tmps[0], final, retries=durable.BACKGROUND_RETRIES, max_wait=durable.BACKGROUND_MAX_WAIT)
            else:
                merge_streams(ffmpeg, tmps, final, self.em)   # shared ffmpeg mux (engines/common.py)
        finally:
            for t in tmps:
                try:
                    t.unlink(missing_ok=True)
                except OSError:
                    pass
        yr.report(info, final, downloaded=True)

    # ------------------------------------------------------------ kinds
    def _single(self, vid: str, q: dict, owner: Optional[dict] = None) -> None:
        """One video.  v0.13 ``owner`` ({mid, name}): who the 动态 that shares it names, when ``view`` tells nobody."""
        em, o = self.em, self.spec.options
        bvid = vid if vid[:2].lower() == "bv" else ""
        aid = vid[2:] if vid[:2].lower() == "av" else ""
        if bvid:
            bvid = "BV" + bvid[2:]
        info = {}
        try:
            info = self.api.view(bvid=bvid, aid=aid)
        except ApiError as e:
            if e.code in (-400, -404, 62002, 62004):
                raise PermanentError(f"视频不存在或已被删除/仅自己可见（{e}）") from None
            if e.code in (-403, 62012):
                raise NeedLogin(f"该视频需要登录才能观看（{e}），请提供 B站 Cookie。") from None
            em.log(f"获取视频信息失败: {e}", "debug")
        except RiskControl as e:
            em.log(f"获取视频信息被风控: {e}（继续交给 yt-dlp）", "debug")
        except OSError as e:                      # v0.12: a network failure (yt-dlp then says what it is)
            em.log(f"获取视频信息失败: {type(e).__name__}: {e}（继续交给 yt-dlp）", "debug")
        owner = (info.get("owner") or owner or {})
        bvid = info.get("bvid") or bvid or f"av{aid}"
        folder = user_dir(self.spec, owner.get("name") or owner.get("mid") or "未知UP主",
                          account=str(owner.get("mid") or ""))
        part = (q.get("p") or [""])[0]
        url = f"https://www.bilibili.com/video/{bvid}" + (f"?p={part}" if part else "")
        if info and info.get("videos", 1) > 1 and not part:
            em.log(f"多P视频：共 {info['videos']} P" + (f"（只下载前 {o.max_items} P）" if o.max_items else ""))

        if not o.videos:
            self._covers(folder, [{"bvid": bvid, "title": info.get("title"), "pubdate": info.get("pubdate"),
                                   "pic": info.get("pic")}])
            return
        done = _Done(folder)
        if not part and not o.max_items:
            files = done.is_done(bvid)
            if files:
                for p in files:
                    em.add_total(1)
                    em.file("skip", str(p), "已下载过")
                return
        with self._runner(folder, playlistend=o.max_items) as yr:
            good = self._grab(yr, url, playlistend=o.max_items)
            got = yr.ok + yr.skip
            # (a part skipped by the size cap is not downloaded; a dry run records nothing - see _download_items)
            if (good and got and not part and not o.max_items and not getattr(yr, "capped", 0)
                    and not is_dry_run(self.spec)):
                done.add(bvid, got)
            if not got:
                self._raise_for(yr)

    @staticmethod
    def _measure(items: Iterator[dict], folder: Path, depth: ListDepth) -> Iterator[dict]:
        """``items`` as they are, each one counted in ``depth`` (v0.12 rounds: a video ``.og_done.txt`` records was
        there before - the record alone, no folder scan per video)."""
        done = _Done(folder)
        for it in items:
            depth.post(bool(it.get("bvid")) and it["bvid"] in done.data)
            yield it

    def _until_known(self, items: Iterator[dict], folder: Path, stop_after: int) -> Iterator[dict]:
        """A newest-first listing cut after ``stop_after`` videos in a row that are already fully downloaded
        (``_Done``): the same rule ``_download_items`` applies, decided *before* older pages are requested,
        so a check that finds nothing new asks for one page instead of the UP主's whole history."""
        done, streak = _Done(folder), 0
        for it in items:
            yield it
            if it.get("bvid") and done.is_done(it["bvid"]):
                streak += 1
                if streak >= stop_after:
                    self.em.log(f"增量更新：连续 {streak} 个视频都已下载过，停止获取更早的投稿"
                                "（想完整检查可取消勾选「只补新内容」）")
                    return
            else:
                streak = 0

    def _profile(self, mid: str) -> None:
        em, o = self.em, self.spec.options
        name = mid
        self.api.visit_space(mid)                 # the page a browser opens first (its own requests follow)
        try:
            card = self.api.card(mid)
            name = card.get("name") or mid
        except ApiError as e:
            if e.code == -404:
                raise PermanentError("该 UP主 不存在") from None
            em.log(f"获取 UP主 信息失败: {e}", "debug")
        except RiskControl as e:
            em.log(f"获取 UP主 信息被风控: {e}", "debug")
        except OSError as e:                      # v0.12: a network failure (the listing says what it is)
            em.log(f"获取 UP主 信息失败: {type(e).__name__}: {e}", "debug")
        em.log(f"UP主: {name} (mid {mid})，正在获取投稿列表…")
        listing = self.api.space_videos(mid, None if self._dated() else o.max_items)
        stop_after = None
        # incremental: stop paging at the first run of already downloaded videos, judged in the UP主's existing
        # folder (found by the mid, also when the name could not be read); without one / with a date range / covers
        # only, the whole listing is read
        known = user_dir(self.spec, name, account=mid, create=False) if o.videos and not self._dated() else None
        depth = ListDepth()                       # v0.12: how deep the listing got (rounds, see below)
        if known is not None:
            plan = plan_scan(self.spec, em, known)
            if plan.forced:
                em.warn(full_scan_note(known, limit_text(o), run_range(o)))
            stop_after = plan.limit
            listing = self._measure(listing, known, depth)
            if stop_after:
                listing = self._until_known(listing, known, stop_after)
        try:
            # newest first: with a date range the selection decides when to stop paging. The listing is
            # enumerated before any download, so a risk-control refusal here never leaves a
            # half-downloaded profile behind: raise and let the scheduler cool down.
            items = self._select(listing, stop_on_older=True)
        except RiskControl as e:
            # v0.12: a full scan for a gap that risk control blocked deep in the list records how deep it got (a
            # round, common.finish_listing): after STUCK_ROUNDS rounds the updates in between are incremental again
            if known is not None and stop_after == 0 and depth.value > 0 and open_gap(known, _user_cookies(self.spec)):
                finish_listing(em, known, complete=False, reason=f"rate_limited: B站投稿列表被风控拦截（{e}）",
                               depth=depth)
            raise RateLimitedError(f"B站风控暂时拦截了投稿列表请求（{e}）：{RATE_HINT}。") from None
        except ApiError as e:
            raise TransientError(f"获取投稿列表失败: {e}") from None
        except OSError as e:                      # v0.12: no connection / DNS / time-out: never risk control
            raise request_error(e, "获取 B站投稿列表失败") from e
        if name == mid and items and items[0].get("author"):
            name = items[0]["author"]
        folder = user_dir(self.spec, name, account=mid)
        short = self._check_listing()
        self._download_items(folder, items, stop_after)
        # 最多 N 个 (listing cut before its end) / a date range: part of the uploads only, the folder's marker stays
        partial = self._dated() or (bool(o.max_items) and not getattr(self.api, "list_done", False))
        finish_listing(em, folder, complete=True, short=short, partial=partial)
        self._opus_after_videos(mid, folder)    # v0.13: the 图文, once the video part has ended complete

    def _check_listing(self) -> str:
        """v0.11: which source listed the uploads (log) and, for a complete arc/search listing, 「列出 N / 共 M」
        against its own total.  Returns the ``short`` reason for ``finish_listing`` ('' = fine / not judged)."""
        api, em, o = self.api, self.em, self.spec.options
        source = getattr(api, "list_source", "")
        if not source:
            return ""
        done = bool(getattr(api, "list_done", False))
        em.log(f"本次投稿列表由 {source} 列出（{api.list_count} 个"
               + ("，已到末尾）" if done else "，未读到末尾：增量更新 / 数量上限 / 日期范围提前停止）"))
        if not done or source != "arc/search" or self._dated() or o.max_items or not api.list_total:
            return ""
        if not check_count(em, api.list_count, api.list_total, "个视频", "B站投稿 "):
            return ""
        reason = f"B站投稿列表只列出 {api.list_count} / 共 {api.list_total} 个视频（arc/search）"
        em.warn(reason + "：列表不完整，下次运行将完整扫描一次")
        return reason

    def _season(self, mid: str, sid: str, series: bool) -> None:
        em, o = self.em, self.spec.options
        meta: dict = {}
        limit = None if self._dated() else o.max_items
        try:
            if series:
                listed = self.api.series(mid, sid, limit, meta)
            else:
                listed = self.api.season(mid, sid, limit, meta)
            # collections follow the UP's own order, not strictly by date -> filter only
            items = self._select(listed, stop_on_older=False)
        except ApiError as e:
            if e.code in (-404, -400):
                raise PermanentError(f"{'列表' if series else '合集'}不存在（{e}）") from None
            raise TransientError(f"获取{'列表' if series else '合集'}失败: {e}") from None
        except RiskControl as e:
            raise RateLimitedError(f"B站风控暂时拦截了合集请求（{e}）：{RATE_HINT}。") from None
        except OSError as e:                      # v0.12: no connection / DNS / time-out: never risk control
            raise request_error(e, f"获取{'列表' if series else '合集'}失败") from e
        name = mid
        try:
            name = self.api.card(mid).get("name") or mid
        except Exception:  # noqa: BLE001
            pass
        title = meta.get("title") or meta.get("name") or sid
        em.log(f"{'列表' if series else '合集'}: {title} · UP主 {name}")
        # created at once unless dry run (a dry run writes no folder, README)
        parent = user_dir(self.spec, name, account=mid)
        word = "列表" if series else "合集"

        def whole_list() -> list:
            # (最多 N 个 listed part of it only, and an old folder shares none of those videos: the whole list decides;
            # refused, the run ends as for its own listing - before any folder is taken, final review regr3 folders-4)
            em.log(f"「最多 {limit} 个」只列出了一部分：完整列出一次{word}，确认原来的文件夹是不是它的")
            try:
                return (self.api.series if series else self.api.season)(mid, sid, None)
            except RiskControl as e:
                raise RateLimitedError(f"B站风控暂时拦截了{word}请求（{e}）：{RATE_HINT}。") from None
            except ApiError as e:
                raise TransientError(f"获取{word}失败: {e}") from None
            except OSError as e:
                raise request_error(e, f"获取{word}失败") from e
        # (which folder is this list's: judged by the whole listing, not by the videos a date range selects)
        owns = list_owner(listed, partial=bool(limit and len(listed) >= limit), more=whole_list)
        folder = list_folder(self.spec, parent, ("列表_" if series else "合集_") + title,
                             list_id=("series:" if series else "season:") + sid, owns=owns)
        # the list is in the UP's own order (new episodes usually come last) and already complete in memory: no
        # newest-first incremental stop, every video is checked (a fully downloaded one costs no request, _Done; with
        # 「只补新内容」 one that keeps failing or needs a login this run lacks is not extracted again either)
        self._download_items(folder, items, stop_after=0, track_failed=True)
        # the whole list came in one go (an API error raises above): a marker the worker left here after an
        # interrupted run goes, failed files keep it (common.finish_listing); 最多 N 个 / a date range keep it
        finish_listing(em, folder, complete=True,
                       partial=self._dated() or bool(o.max_items and len(items) >= o.max_items))

    def _favlist(self, mid: str, fid: str) -> None:
        em, o = self.em, self.spec.options
        if not fid:
            folders = self.api.fav_folders(mid)
            if not folders:
                raise NeedLogin("没有找到公开的收藏夹（可能全部是私密收藏夹，需要提供 Cookie）。")
            em.log(f"未指定收藏夹，下载全部 {len(folders)} 个公开收藏夹")
            for f in folders:
                self._favlist(mid, str(f["id"]))
            return
        meta: dict = {}
        limit = None if self._dated() else o.max_items
        # favourites are ordered by the time they were saved -> filter, never stop early
        try:
            listed = self.api.favlist(fid, limit, meta)
            items = self._select(listed, stop_on_older=False)
        except RiskControl as e:
            raise RateLimitedError(f"B站风控暂时拦截了收藏夹请求（{e}）：{RATE_HINT}。") from None
        except ApiError as e:
            raise TransientError(f"获取收藏夹失败: {e}") from None
        except OSError as e:                      # v0.12: no connection / DNS / time-out: never risk control
            raise request_error(e, "获取收藏夹失败") from e
        upper = meta.get("upper") or {}
        owner = upper.get("name") or mid or "收藏夹"
        title = meta.get("title") or fid
        em.log(f"收藏夹: {title} · {owner}（{meta.get('media_count', len(items))} 个）")
        # in the folder of the favourites' owner (his mid; a medialist/detail/ml<fid> link names none)
        parent = user_dir(self.spec, owner, account=str(upper.get("mid") or mid or ""))

        def whole_list() -> list:                       # (see _season)
            em.log(f"「最多 {limit} 个」只列出了一部分：完整列出一次收藏夹，确认原来的文件夹是不是它的")
            try:
                return self.api.favlist(fid, None)
            except RiskControl as e:
                raise RateLimitedError(f"B站风控暂时拦截了收藏夹请求（{e}）：{RATE_HINT}。") from None
            except ApiError as e:
                raise TransientError(f"获取收藏夹失败: {e}") from None
            except OSError as e:
                raise request_error(e, "获取收藏夹失败") from e
        folder = list_folder(self.spec, parent, "收藏_" + title, list_id=f"fav:{fid}",
                             owns=list_owner(listed, partial=bool(limit and len(listed) >= limit), more=whole_list))
        self._download_items(folder, items)
        finish_listing(em, folder, complete=True,          # (see _season)
                       partial=self._dated() or bool(o.max_items and len(items) >= o.max_items))

    def _generic(self, url: str, label: str, sub: str) -> None:
        o = self.spec.options
        folder = user_dir(self.spec, label)
        if not o.videos:
            self.em.warn("该链接只包含视频，未勾选视频下载")
            return
        url = canonical_url(url)           # never hand a look-alike host to yt-dlp's generic extractor
        tmpl_dir = folder / "%(series,playlist_title,uploader|未命名)s"
        self.api.prepare()
        # playlist-like URL handled entirely by yt-dlp; the runner's match_filter applies the
        # date range on the same Asia/Shanghai day as the %(og_date)s file prefix
        with self._runner(folder, playlistend=o.max_items, date_filter=True) as yr:
            # yt-dlp trims its output template before joining the output paths.
            # Keep the metadata-dependent directory outside that filename budget.
            yr.ydl.params["outtmpl"]["default"] = OUTNAME
            previous_hook = getattr(yr, "info_hook", None)

            def route_folder(info):
                if previous_hook:
                    previous_hook(info)
                subfolder = yr.ydl.evaluate_outtmpl(tmpl_dir.name, info, sanitize=True)
                output_folder = literal_output_path(folder / subfolder)
                paths = yr.ydl.params.setdefault("paths", {})
                paths["home"] = paths["temp"] = output_folder

            yr.info_hook = route_folder
            yr.download(url)
            if not (yr.ok + yr.skip):
                # v0.12: a 图文 / 动态 / 专栏 link without a video is no failure of the platform: no retry, no
                # 「平台多次失败」, no extractor update (a dynamic that shares a video is downloaded above)
                if is_text_post(url) and _NO_VIDEO_RE.search(yr.last_error or ""):
                    raise UnsupportedError(TEXT_POST_UNSUPPORTED)
                self._raise_for(yr)

    def _raise_for(self, yr: YtdlRunner) -> None:
        err = yr.last_error or ""
        if yr.login_problem or re.search(r"(大会员|premium|login|登录|仅限|charge|付费)", err, re.I):
            raise NeedLogin("该内容需要登录/大会员/付费才能下载，请在设置中提供 B站 Cookie。" + (f"\n{err}" if err else ""))
        if re.search(r"geo|地区|region", err, re.I):
            raise PermanentError("该内容有地区限制（通常仅限中国大陆），请设置代理后重试。\n" + err)
        if re.search(r"412|-352|352\)|风控|Precondition Failed|blocked by server", err, re.I):
            raise RateLimitedError(f"B站风控暂时拦截了请求（{err}）：{RATE_HINT}。")
        if re.search(r"不存在|已删除|稿件不可见|404|not found|unavailable", err, re.I):
            raise PermanentError(f"视频不存在或不可用：{err}")
        if yr.fail:
            raise TransientError(f"B站下载失败：{err or '未知错误'}")

    # ------------------------------------------------------------ v0.13 图文
    def _opus_cap(self) -> Optional[int]:
        """Older 图文 this run may fetch: an update that only adds what is new (「只补新内容」, every subscription
        update - also its one full scan after an interrupted attempt, ``rescan``) or a subscription's task at most
        ``RUN_DEFAULT``; a one-off task that asks for everything the rest of the day's quota."""
        o = self.spec.options
        if int(o.stop_on_existing or 0) > 0 or getattr(o, "rescan", False) or getattr(self.spec, "folder_hint", ""):
            return bili_opus.RUN_DEFAULT
        return None

    def _opus_after_videos(self, mid: str, folder: Optional[Path]) -> None:
        """The 图文 of a works-page / 动态-page run, once the video part has ended complete (``finish_listing`` ran and
        no download of it is left: ``Emitter.settled``).  Never raises but a LocalError: the video part's outcome
        stays what it was."""
        if not bili_opus.enabled(self.spec):
            return
        settled = getattr(self.em, "settled", None)
        if callable(settled) and not settled(folder):
            self.em.log("投稿视频还有文件没下载完，本次不下载图文", "debug")
            return
        self._opus_phase(mid, folder)

    def _opus_only(self, mid: str) -> None:
        """The 图文 page (space/<mid>/upload/opus) as a one-off task: the 图文 only."""
        em = self.em
        if not self.spec.options.images:
            em.warn("这是 UP主 的图文页，未勾选图片下载，没有可下载的内容")
            return
        if bili_opus.switched_off():
            em.warn("图文下载已关闭（诊断开关 OG_BILI_OPUS=0）")
            return
        self.api.visit_space(mid, "upload/opus")
        name = mid
        try:
            name = self.api.card(mid).get("name") or mid
        except ApiError as e:
            if e.code == -404:
                raise PermanentError("该 UP主 不存在") from None
            em.log(f"获取 UP主 信息失败: {e}", "debug")
        except (RiskControl, OSError) as e:
            em.log(f"获取 UP主 信息失败: {type(e).__name__}: {e}", "debug")
        em.log(f"UP主: {name} (mid {mid})，正在获取图文列表…")
        self._opus_phase(mid, user_dir(self.spec, name, account=mid), page=True)

    def _opus_phase(self, mid: str, folder: Optional[Path], page: bool = False) -> None:
        """One 图文 run of the UP主 ``mid`` into ``folder`` (``_OpusPhase``).  Refused (412 / -352): ``rate_cut``, no
        older 图文 for the rest of the day, the phase ends.  B站 changed / a request failed: one warning.  Only this
        machine's problem (LocalError) is raised - except for the 图文 page (``page``), which ends like any listing
        when nothing could be fetched."""
        ph = _OpusPhase(self, mid, folder, cap=None if page else self._opus_cap())
        try:
            try:
                try:
                    ph.run()
                finally:
                    ph.wait()                       # (raises the LocalError a download stopped the task with)
            except LocalError:
                raise
            except RiskControl as e:
                ph.quota.stop()
                if page and not ph.files:
                    raise _opus_error(e, "图文列表") from None
                cut = getattr(self.em, "rate_cut", None)
                if callable(cut):
                    cut(f"B站图文被风控截断（{e}）")
                self.em.warn(f"B站风控拦截了图文请求（{e}）：本次不再下载图文"
                             + ("" if page else "，视频照常") + "；今天不再补更早的图文")
            except Exception as e:  # noqa: BLE001 - B站 changed / a request failed: never the video part's failure
                err = request_error(e, "获取 B站图文失败") if isinstance(e, OSError) else None
                if isinstance(err, LocalError):
                    raise err from e
                if page and not ph.files:
                    raise (err or _opus_error(e, "图文列表")) from e
                why = f"{type(e).__name__}: {e}" if err is not None else str(e)
                self.em.warn(OPUS_SKIP_WARN.format(why=why[:200]))
            else:
                if page and ph.pages and not any(fp.ids for fp in ph.pages.values()):
                    self.em.warn("没有找到任何图文")      # (the 图文 page: as 「没有找到任何视频」 for the works page)
            try:
                ph.settle()                         # (the downloads ended: 图文 left incomplete count one more update)
                ph.release_top()                    # (... and the top moves past the new ones that are complete now)
            except Exception as e:  # noqa: BLE001 - the bookkeeping never fails the task
                self.em.log(f"图文台账更新失败: {type(e).__name__}: {e}", "debug")
            ph.report()
        finally:
            close_quietly(ph)

    def _opus_article(self, op: bili_opus.Opus) -> bili_opus.Opus:
        """A 专栏-style 图文: every picture and the whole text from its page."""
        full = bili_opus.parse_page(bili_opus.page_state(self.api.opus_page(op.id)) or {})
        full.id = op.id
        full.mid, full.author = full.mid or op.mid, full.author or op.author
        full.ts, full.title = full.ts or op.ts, full.title or op.title
        if full.kind == bili_opus.TEXT and op.pics:     # (no picture found on the page: the detail's, never none)
            full.kind, full.pics = bili_opus.PICS, list(op.pics)
        full.text = full.text or op.text
        return full

    def _opus_link(self, oid: str, url: str) -> None:
        """A single 图文 / 动态 link: its pictures (live photos with their motion part) and caption into the UP主's
        folder; a 动态 that shares a video -> that video (``_single``); a forward -> its original, in the original
        author's folder; 充电专属 / 仅粉丝可见 -> NeedLogin; text only -> a warning.  The original of a forward and the
        shared video are carried along: one the user deleted before stays deleted (``base.secondary_deleted``)."""
        em, o = self.em, self.spec.options
        try:
            op = bili_opus.parse_detail(self.api.opus_detail(oid))
        except LocalError:
            raise
        except Exception as e:  # noqa: BLE001
            raise self._link_error(e) from e
        primary = True
        if op.kind == bili_opus.FORWARD:
            orig = op.orig
            if orig is None or orig.kind == bili_opus.GONE or not orig.id:
                why = (orig.hint if orig else "") or "没有原作"
                em.warn(f"这条动态转发的原作已删除或不可见（{why}），没有可下载的内容")
                return
            em.log(f"转发的动态：下载原作 {orig.id}（{orig.author or orig.mid}）")
            op, primary = orig, False
        if op.kind == bili_opus.VIDEO:
            return self._shared_video(op)
        if op.kind == bili_opus.OTHER:
            return self._generic(url, "其他", "other")
        if op.kind == bili_opus.GONE:
            raise PermanentError(f"图文不存在或已被删除（{op.hint}）")
        if op.kind == bili_opus.ARTICLE:
            try:
                op = self._opus_article(op)
            except LocalError:
                raise
            except Exception as e:  # noqa: BLE001
                raise self._link_error(e) from e
        if op.kind == bili_opus.BLOCKED:
            raise NeedLogin(OPUS_BLOCKED.format(hint=op.hint or "需要充电或关注"))
        if op.kind == bili_opus.TEXT:
            em.warn(OPUS_TEXT_ONLY)
            return
        if not o.images:
            em.warn("这是图文链接，未勾选图片下载")
            return
        folder = user_dir(self.spec, op.author or op.mid or "未知UP主", account=op.mid)
        em.log(f"图文 {op.id} · {op.author or op.mid}：{len(op.pics)} 张图 → {folder}")
        ph = _OpusPhase(self, op.mid, folder, cap=None, secondary=not primary)
        try:
            try:
                ph.lay_out(op)
            finally:
                ph.wait()
        finally:
            close_quietly(ph)

    @staticmethod
    def _link_error(e: BaseException) -> EngineError:
        """The error of a single 图文 link's request; refused (412 / -352): no older 图文 for the rest of the day
        either, as after a refusal in the 图文 phase."""
        if isinstance(e, RiskControl):
            try:
                bili_opus.Quota().stop()
            except Exception:  # noqa: BLE001 - the quota file never hides the refusal
                pass
        return _opus_error(e)

    def _shared_video(self, op: bili_opus.Opus) -> None:
        """The video a 动态 shares, as its own link gets it (the uploader's folder), unless the user deleted it
        before."""
        self.em.log(f"这条动态分享了视频 {op.bvid}：下载这个视频")
        folder = user_dir(self.spec, op.author or op.mid, account=op.mid, create=False) if op.mid else None
        if folder is not None and self._video_deleted(folder, op.bvid):
            return
        self._single(op.bvid, {}, owner={"mid": op.mid, "name": op.author} if op.mid else None)

    def _video_deleted(self, folder: Path, bvid: str) -> bool:
        """A file of ``bvid`` in ``folder`` was deleted to the recycle bin (``base.secondary_deleted`` logs it once)."""
        try:
            text = (Path(folder) / _base.DELETED_FILE).read_text("utf-8-sig", errors="replace")
        except OSError:
            return False
        tag = f"_{bvid}"
        return any(tag in name and _base.secondary_deleted(Path(folder) / name, self.em)
                   for name, _ in _base.parse_deleted(text))
