"""Douyin web API access without a browser (``DyClient``), with the old hidden
QtWebEngine signer (``DyBrowser``) kept as an optional fallback.

What works in pure Python (``requests`` + ``dy_abogus``), measured Nov 2026:
  * single works (video / 图文 / live photos): the mobile share page
    ``https://www.iesdouyin.com/share/video/<id>`` is server-side rendered when a
    ``ttwid`` cookie is sent; ``window._ROUTER_DATA`` carries the full item
    (desc, author, create_time, statistics, images, video id). The video is
    fetched through ``aweme.snssdk.com/aweme/v1/play/?video_id=…&ratio=1080p``
    which redirects to the same file as the web API's best ``bit_rate`` gear.
  * ``/aweme/v1/web/user/profile/other/`` (nickname, work count) and a few other
    read-only endpoints accept a Python ``a_bogus`` signature (``get_json``).
What does NOT work without a browser: ``/aweme/v1/web/aweme/post/``,
``/aweme/v1/web/mix/aweme/``, ``/aweme/v1/web/aweme/detail/`` … are behind the
"ArgusSecurityPlugin" gate that wants a ``uifid`` plus an ``x-secsdk-web-signature``
minted by Douyin's secsdk runtime (server-certificate bound). For those the
engine falls back to ``DyBrowser`` when PySide6-WebEngine is installed
(``DyClient.browser()``); the "lite" build raises ``BrowserUnavailable``.

Page-driven listing (``DyBrowser.list_begin / list_next / list_end``): the anonymous
listing API stops after ~44 works. The browser can instead load the real user /
collection page with fetch / XHR capture hooks injected at document creation
(``_JS_HOOK``) and scroll it, so the page itself requests the following pages with
its own signature and the captured ``aweme_list`` items are handed to the engine in
batches. Anonymous pages show "登录后查看更多作品" after the first page (reported as
``login_wall``); a slider captcha raises ``CaptchaRequired``.

Login cookies (the login helper's ``cookies/douyin.txt``, a user cookies.txt or a browser): a
``sessionid`` / ``sessionid_ss`` cookie means logged in. The cookies file is sent as it is, expiry
ignored (the login helper writes 0 for session cookies, which ``requests`` would otherwise never
send); ``DyClient.login_expired`` only reports that the file's own expiry of the login has passed.

v0.13: ``DyBrowser.memory()`` reads the private memory of the page's render process (``private_bytes``, Windows) and the
works the page shows after every signed request (``last_mem``) and in every listing batch (``"mem"``); the engine and
the signing service log it (``mem_text``) - the curve the first logged-in test brings back.
"""
from __future__ import annotations

import copy
import http.cookiejar
import json
import os
import random
import re
import time
from typing import Optional
from urllib.parse import urlencode, urlparse

# v0.12: the hidden page's render process died (out of memory, killed): the listing ends as an interruption - never a
# login problem or risk control (the engines say ``BROWSER_CRASHED``; the text lives in core.errors, where the scheduler
# finds it without importing an engine, and is still exported from here)
from ..core.errors import BROWSER_CRASHED
from . import dy_abogus as ab

HOME = "https://www.douyin.com/"
IOS_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
          "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")


class BrowserUnavailable(RuntimeError):
    pass


class ArgusBlocked(RuntimeError):
    """The endpoint is protected by Douyin's Argus gate (needs the browser signer)."""


class CaptchaRequired(RuntimeError):
    """The page shows a slider captcha / verification dialog: a human (logged-in
    browser) must solve it. The engine turns this into ``NeedLogin``."""


class BrowserCrashed(RuntimeError):
    """The hidden page's render process died (``renderProcessTerminated``): what was asked of it never comes."""

    def __init__(self, message: str = ""):
        super().__init__(message or BROWSER_CRASHED)


def watch_renderer(page, owner, log) -> None:
    """Connect ``page.renderProcessTerminated`` to ``owner``: an abnormal end sets ``owner.crashed`` (status + exit
    code) and quits the event loops ``owner._loops`` runs (``js`` / ``wait`` return at once instead of waiting for
    their time-out).  Nothing else happens in the signal: the owner of the browser swaps it at a safe point."""
    def terminated(status, code) -> None:
        try:
            name = getattr(status, "name", str(status))
            if name.startswith("Normal"):
                return
            owner.crashed = f"{name} {int(code)}"
            log(f"内置浏览器的页面进程意外退出（{owner.crashed}）")
            for loop in list(owner._loops):
                loop.quit()
        except Exception:  # noqa: BLE001 - never let a signal handler break the page
            pass

    try:
        page.renderProcessTerminated.connect(terminated)
    except Exception as e:  # noqa: BLE001 - old Qt: a dead page only times out
        log(f"无法监视浏览器页面进程: {e}")


# ---------------------------------------------------------------- v0.13: the hidden page's memory (logged per batch)
MB = 1024 * 1024
_PMC = None                     # PROCESS_MEMORY_COUNTERS_EX + the two DLL calls, made once (Windows only)


def private_bytes(pid: int) -> Optional[int]:
    """Private bytes (commit charge) of process ``pid`` - what Task Manager calls 「提交大小」 and what runs out when a
    page grows without bound; None when it cannot be read (not Windows, no such process, no access)."""
    global _PMC
    try:
        pid = int(pid or 0)
        if pid <= 0 or os.name != "nt":
            return None
        if _PMC is None:
            import ctypes
            from ctypes import wintypes

            class Counters(ctypes.Structure):
                _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                            ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                            ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t),
                            ("PeakPagefileUsage", ctypes.c_size_t), ("PrivateUsage", ctypes.c_size_t)]

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            psapi = ctypes.WinDLL("psapi", use_last_error=True)
            k32.OpenProcess.restype = wintypes.HANDLE
            k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
            _PMC = (ctypes, Counters, k32, psapi)
        ctypes, Counters, k32, psapi = _PMC
        h = k32.OpenProcess(0x1000 | 0x0010, False, pid)     # PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ
        if not h:
            return None
        try:
            c = Counters()
            c.cb = ctypes.sizeof(Counters)
            if not psapi.GetProcessMemoryInfo(h, ctypes.byref(c), c.cb):
                return None
            return int(c.PrivateUsage)
        finally:
            k32.CloseHandle(h)
    except Exception:  # noqa: BLE001 - a reading is a hint only
        return None


def renderer_mb(page, reader=None) -> Optional[float]:
    """Private memory (MB) of ``page``'s render process (``renderProcessPid``); ``reader(pid)`` -> bytes replaces
    :func:`private_bytes` (tests).  None when unknown."""
    try:
        pid = int(page.renderProcessPid() or 0)
    except Exception:  # noqa: BLE001 - old Qt, a page being deleted
        return None
    got = (reader or private_bytes)(pid) if pid > 0 else None
    return round(got / MB, 1) if isinstance(got, (int, float)) and got >= 0 else None


def mem_text(what: str, mem: Optional[dict], final: bool = False) -> str:
    """The log line of one reading (``mem`` = ``{"mb": float | None, "cards": int | None}``):
    「内置浏览器内存（抖音签名页）：渲染进程 452 MB，页面卡片 1500 个」, 「…（小红书主页，列表结束）…」."""
    mem = mem if isinstance(mem, dict) else {}
    mb, cards = mem.get("mb"), mem.get("cards")
    size = f"{float(mb):.0f} MB" if isinstance(mb, (int, float)) and not isinstance(mb, bool) else "未知"
    count = f"，页面卡片 {int(cards)} 个" if isinstance(cards, int) and not isinstance(cards, bool) and cards >= 0 \
        else ""
    return f"内置浏览器内存（{what}{'，列表结束' if final else ''}）：渲染进程 {size}{count}"


# distinct works the 抖音 page shows (a card links to /video/<id>, /note/<id> or /slides/<id>)
_JS_WORK_CARDS = r"""
(function(){ var seen = {}, n = 0, a = document.querySelectorAll('a[href*="/video/"], a[href*="/note/"], '
  + 'a[href*="/slides/"]');
  for (var i = 0; i < a.length; i++) {
    var m = (a[i].getAttribute('href') || '').match(/\/(?:video|note|slides)\/(\d+)/);
    if (m && !seen[m[1]]) { seen[m[1]] = 1; n++; } }
  return n; })()
"""


# ---------------------------------------------------------------- page-driven listing (scroll) settings
def _env_num(name: str, default, cast=float):
    try:
        v = os.environ.get(name)
        return cast(v) if v else default
    except (TypeError, ValueError):
        return default


SCROLL_WAIT_MS = _env_num("OG_DY_SCROLL_WAIT_MS", 1300, int)   # pause after each scroll-to-bottom
# v0.11: logged in, every pause gets 0..N ms on top (a steady rhythm looks like a bot to the risk control)
SCROLL_JITTER_MS = _env_num("OG_DY_SCROLL_JITTER_MS", 900, int)
SCROLL_IDLE_MAX = _env_num("OG_DY_SCROLL_IDLE", 8, int)        # scrolls without a new page -> give up
SCROLL_TIMEOUT = _env_num("OG_DY_SCROLL_TIMEOUT", 180.0)       # whole scroll phase of one anonymous task (s)
# logged in, the page keeps loading pages (an anonymous one stops at the login wall at once)
SCROLL_TIMEOUT_LOGIN = _env_num("OG_DY_SCROLL_TIMEOUT_LOGIN", 1200.0)
LIST_OPEN_RELOADS = _env_num("OG_DY_LIST_RELOADS", 3, int)     # page reloads when its own first listing fails
LIST_FIRST_PAGE_WAIT = 12.0                                    # s to wait for the page's own first listing
CAPTCHA_MSG = ("抖音要求人机验证（滑块）。请右键任务 →「登录 抖音 并重试」（或在「登录管理」里重新登录抖音）"
               "打开登录窗口，在窗口里打开该主页（或作品页）完成滑块验证，点「保存登录状态」后重试")
LOGIN_WALL_TEXT = "登录后查看更多作品"
LOGIN_COOKIES = ("sessionid", "sessionid_ss")                  # either one means "logged in"


def _sendable(ck):
    """A copy of one of the user's cookies that ``requests`` will send. The cookies file's expiry is dropped:
    the login helper writes 0 for session cookies (``MozillaCookieJar`` loads that as "expired" and requests
    never sends an expired cookie), and the hidden browser gets the same cookies without expiry anyway."""
    if isinstance(ck, http.cookiejar.Cookie):
        c = copy.copy(ck)
        c.expires, c.discard = None, True
        return c
    from requests.cookies import create_cookie

    return create_cookie(ck.name, ck.value or "", domain=getattr(ck, "domain", "") or "",
                         path=getattr(ck, "path", "/") or "/", secure=bool(getattr(ck, "secure", False)))


def _expiry(ck) -> float:
    """The cookie's recorded expiry as a unix time, 0 for a session cookie / none."""
    try:
        return float(getattr(ck, "expires", None) or 0)
    except (TypeError, ValueError):
        return 0.0


_QUERY = re.compile(r"(https?://[^\s?'\"]*|url: /[^\s?'\"]*)\?[^\s'\")]*")


def net_error_text(e: BaseException) -> str:
    """「网络错误 <Type>: <message>」 of a request that failed on the way (v0.12: the message stays - it tells a network
    that is down, e.g. ``getaddrinfo failed`` / ``NameResolutionError``, from the platform's refusal; the signed query
    of the URL it quotes is cut, it says nothing and is long)."""
    msg = _QUERY.sub(lambda m: m.group(1) + "?…", str(e))
    return f"网络错误 {type(e).__name__}: {msg[:1000]}"


# ====================================================================== pure Python
class DyClient:
    """requests-based Douyin client. Surface compatible with the old ``DyBrowser``:
    ``open() / get_json() / wait() / close() / has_login_cookie / api_timeout``."""

    api_timeout = 30.0

    def __init__(self, ua: Optional[str] = None, proxy: Optional[str] = None, cookiejar=None, log=None,
                 visitor_identity: bool = False):
        """``visitor_identity`` (anonymous tasks, i.e. ``cookiejar is None``): start with the ttwid /
        s_v_web_id / msToken an earlier task got and keep this session's ones for the next task
        (core/visitor.py) instead of registering a new ttwid every time.  Only this requests session uses
        them -- the hidden browser (``browser()``) keeps its own off-the-record profile, so its cookie
        "profile key" (dy_service) and with it the warm signer are unaffected."""
        import requests

        self._log = log or (lambda m: None)
        self.ua = ua or ab.DEFAULT_UA
        m = re.search(r"Chrome/([\d.]+)", self.ua)
        self.chrome_ver = m.group(1) if m else "140.0.0.0"
        self.proxy = proxy
        self.s = requests.Session()
        if proxy:
            self.s.proxies = {"http": proxy, "https": proxy}
        self.s.headers.update({
            "User-Agent": self.ua, "Referer": HOME, "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "sec-ch-ua": f'"Chromium";v="{self.chrome_ver.split(".")[0]}", "Not=A?Brand";v="24", '
                         f'"Google Chrome";v="{self.chrome_ver.split(".")[0]}"',
            "sec-ch-ua-mobile": "?0", "sec-ch-ua-platform": '"Windows"',
            "sec-fetch-dest": "empty", "sec-fetch-mode": "cors", "sec-fetch-site": "same-origin",
        })
        self.has_login_cookie = False
        # every login cookie carries an expiry from the cookies file and all of them are past: the login has
        # most likely expired (only a hint, the cookies are still sent -- the server decides)
        self.login_expired = False
        self.login_expires = 0.0      # the latest such expiry (unix time), 0 = session cookie / unknown
        self.cookiejar = cookiejar
        if cookiejar is not None:
            expiries = []
            for ck in cookiejar:
                dom = ck.domain or ""
                if "douyin" not in dom and "bytedance" not in dom:
                    continue
                self.s.cookies.set_cookie(_sendable(ck))
                if ck.name in LOGIN_COOKIES:
                    self.has_login_cookie = True
                    expiries.append(_expiry(ck))
            if expiries and all(expiries):
                self.login_expires = max(expiries)
                self.login_expired = self.login_expires < time.time()
        self.visitor = bool(visitor_identity) and cookiejar is None
        self._stored_ttwid = ""            # the ttwid this session started with from the visitor store
        if self.visitor:
            from ..core import visitor as _visitor

            if _visitor.apply(self.s, "douyin"):
                self._stored_ttwid = self._cookie("ttwid")
            _visitor.track(self.s, "douyin")
        self.ms_token = self._cookie("msToken")
        self.verify_fp = self._cookie("s_v_web_id") or ab.gen_verify_fp()
        self.ttwid = self._cookie("ttwid")
        self.webid = ""
        self.ready_url = ""
        self.argus_blocked = False
        self._br = None

    # ------------------------------------------------------------ cookies
    def _has(self, name: str) -> bool:
        return any(c.name == name for c in self.s.cookies)

    def _cookie(self, name: str) -> str:
        for c in self.s.cookies:
            if c.name == name:
                return c.value or ""
        return ""

    def _set(self, name: str, value: str) -> None:
        for dom in (".douyin.com", ".iesdouyin.com"):
            self.s.cookies.set(name, value, domain=dom, path="/")

    def _ensure_tokens(self, force_ms: bool = False, force_ttwid: bool = False) -> None:
        if force_ttwid and self._stored_ttwid and self.ttwid == self._stored_ttwid:
            # the kept visitor ttwid did not get the data: never save it again, register a new one
            from ..core import visitor as _visitor

            _visitor.forget("douyin", self.s)
            self._stored_ttwid = ""
            for c in [c for c in self.s.cookies if c.name == "ttwid"]:
                try:
                    self.s.cookies.clear(c.domain, c.path, c.name)
                except KeyError:
                    pass
        if force_ttwid or not self.ttwid:
            tt = ab.register_ttwid(self.s, self.ua, timeout=15)
            if tt:
                self.ttwid = tt
            elif not self.ttwid:
                self._log("注册 ttwid 失败（网络问题？），继续尝试匿名请求")
        if self.ttwid:
            self._set("ttwid", self.ttwid)
        if force_ms or not self.ms_token:
            self.ms_token = ab.gen_mstoken()
        self._set("msToken", self.ms_token)
        self._set("s_v_web_id", self.verify_fp)

    # ------------------------------------------------------------ DyBrowser-compatible surface
    def wait(self, ms: int) -> None:
        time.sleep(max(0, ms) / 1000.0)

    def open(self, url: str, timeout: float = 45) -> dict:
        """No page to load: just make sure session cookies exist and remember the referer."""
        self._ensure_tokens()
        self.ready_url = url
        self.s.headers["Referer"] = url
        return {"ua": self.ua}

    def base_params(self) -> dict:
        v = self.chrome_ver
        return {
            "device_platform": "webapp", "aid": "6383", "channel": "channel_pc_web",
            "update_version_code": "170400", "pc_client_type": "1", "pc_libra_divert": "Windows",
            "support_h265": "1", "support_dash": "0", "cpu_core_num": "8",
            "version_code": "290100", "version_name": "29.1.0", "cookie_enabled": "true",
            "screen_width": "1920", "screen_height": "1080", "browser_language": "zh-CN",
            "browser_platform": "Win32", "browser_name": "Chrome", "browser_version": v,
            "browser_online": "true", "engine_name": "Blink", "engine_version": v,
            "os_name": "Windows", "os_version": "10", "device_memory": "8", "platform": "PC",
            "downlink": "10", "effective_type": "4g", "round_trip_time": "50",
        }

    def signed_url(self, path: str, params: dict) -> str:
        q = dict(self.base_params())
        q.update(params)
        if self.webid:
            q["webid"] = self.webid
        q.update({"msToken": self.ms_token, "verifyFp": self.verify_fp, "fp": self.verify_fp})
        qs = urlencode(q)
        qs += "&a_bogus=" + ab.ABogus(self.ua).sign(qs)
        return "https://www.douyin.com" + path + "?" + qs

    def get_json(self, path: str, params: dict, timeout: float = 0, retries: int = 3) -> Optional[dict]:
        """Signed GET. Returns parsed JSON, {} for an empty 200 body (anonymous /
        risk-control refusal after retries), raises ``ArgusBlocked`` for gated
        endpoints and ``RuntimeError`` for other failures."""
        import requests

        timeout = timeout or self.api_timeout
        self._ensure_tokens()
        last, cause = "", None
        for attempt in range(1, retries + 1):
            url = self.signed_url(path, params)
            try:
                r = self.s.get(url, timeout=timeout)
            except requests.RequestException as e:
                # v0.12: the original text stays (a network that is down is told from the platform's refusal)
                last, cause = net_error_text(e), e
                self._log(f"抖音接口重试 {attempt}/{retries}: {last}")
                time.sleep(1.0 * attempt)
                continue
            cause = None
            body = r.text or ""
            if r.status_code == 403 and "ArgusSecurityPlugin" in body:
                self.argus_blocked = True
                raise ArgusBlocked(f"抖音接口 {path} 需要浏览器内核签名 ({body.strip()[:60]})")
            if r.status_code == 200 and body.lstrip().startswith("{"):
                return r.json()
            if r.status_code == 200 and not body.strip():
                last = "空响应（风控）"
                if attempt < retries:
                    # a fresh msToken / ttwid usually clears a one-off risk-control refusal
                    # (a logged-in client keeps the user's own ttwid: a new device next to a login looks odd)
                    self._ensure_tokens(force_ms=True, force_ttwid=attempt >= 2 and not self.has_login_cookie)
                    self._log(f"抖音接口返回空内容，更换 msToken 后重试 {attempt}/{retries}")
                    time.sleep(1.0 * attempt)
                    continue
                return {}
            last = f"HTTP {r.status_code} {body[:80]}"
            self._log(f"抖音接口重试 {attempt}/{retries}: {last}")
            time.sleep(1.5 * attempt)
        raise RuntimeError(f"抖音接口请求失败: {last}") from cause

    # ------------------------------------------------------------ share page (signature-free detail)
    def share_detail(self, aweme_id: str, retries: int = 3) -> Optional[dict]:
        """Return the aweme item dict for one work from the mobile share page, or None.
        Raises RuntimeError on network failure."""
        import requests

        self._ensure_tokens()
        hdr = {"User-Agent": IOS_UA, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
               "Accept-Language": "zh-CN,zh;q=0.9", "Referer": "https://www.douyin.com/",
               "sec-fetch-dest": "document", "sec-fetch-mode": "navigate", "sec-fetch-site": "none",
               "sec-ch-ua": None, "sec-ch-ua-mobile": None, "sec-ch-ua-platform": None}
        last, cause = "", None
        for attempt in range(1, retries + 1):
            try:
                r = self.s.get(f"https://www.iesdouyin.com/share/video/{aweme_id}", headers=hdr,
                               timeout=self.api_timeout, allow_redirects=True)
            except requests.RequestException as e:
                last, cause = net_error_text(e), e          # v0.12: the original text stays
                self._log(f"抖音分享页重试 {attempt}/{retries}: {last}")
                time.sleep(1.0 * attempt)
                continue
            cause = None
            m = re.search(r"window\._ROUTER_DATA\s*=\s*(\{.*?\})\s*</script>", r.text, re.S)
            if not m:
                last = f"HTTP {r.status_code}，页面无数据" + ("（风控验证页）" if "验证" in r.text[:3000] else "")
                self._log(f"抖音分享页重试 {attempt}/{retries}: {last}")
                self._ensure_tokens(force_ttwid=not self.has_login_cookie)
                time.sleep(1.0 * attempt)
                continue
            try:
                data = json.loads(m.group(1))
            except ValueError:
                last = "页面数据解析失败"
                continue
            info = None
            for v in (data.get("loaderData") or {}).values():
                if isinstance(v, dict) and isinstance(v.get("videoInfoRes"), dict):
                    info = v["videoInfoRes"]
                    break
            if info is None:
                # SSR happened but without the item: usually a missing/expired ttwid -> refresh once
                last = "页面未渲染作品数据"
                self._log(f"抖音分享页重试 {attempt}/{retries}: {last}（刷新 ttwid）")
                self._ensure_tokens(force_ttwid=not self.has_login_cookie)
                time.sleep(0.8 * attempt)
                continue
            items = info.get("item_list") or []
            if items:
                return items[0]
            fl = info.get("filter_list") or []
            if fl:
                msg = (fl[0] or {}).get("detail_msg") or (fl[0] or {}).get("notice") or ""
                raise RuntimeError(f"作品不可用: {msg or '已删除、仅作者可见或需要登录'}")
            return None
        raise RuntimeError(f"获取作品 {aweme_id} 失败: {last}") from cause

    # ------------------------------------------------------------ browser fallback
    def browser(self):
        """Lazily obtain the hidden QtWebEngine signer: the shared signing service
        (``dy_service``) when available, else an in-process ``DyBrowser``.
        Raises ``BrowserUnavailable`` in the lite build."""
        if self._br is None:
            from .dy_service import connect_browser

            self._br = connect_browser(proxy=self.proxy, cookiejar=self.cookiejar, log=self._log)
            self._br.api_timeout = self.api_timeout
        return self._br

    def close(self) -> None:
        try:
            if self._br is not None:
                self._br.close()
                self._br = None
        except Exception:  # noqa: BLE001
            pass
        try:
            self.s.close()
        except Exception:  # noqa: BLE001
            pass


def browser_available() -> bool:
    if os.environ.get("OG_FORCE_LITE") == "1":  # test hook: behave like the lite build
        return False
    try:
        import PySide6.QtWebEngineWidgets  # noqa: F401
        return True
    except Exception:  # noqa: BLE001
        return False


CHROMIUM_FLAGS = ("--disable-gpu --mute-audio --log-level=3 "
                  "--autoplay-policy=document-user-activation-required")


def qt_env_defaults() -> None:
    """Chromium / Qt logging flags for the hidden signer; must run before Qt is imported.
    An existing ``QTWEBENGINE_CHROMIUM_FLAGS`` wins (tests / tests/tools/dy_mem_probe.py)."""
    os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS", CHROMIUM_FLAGS)
    os.environ.setdefault("QT_LOGGING_RULES", "qt.webenginecontext.debug=false;js=false")


# ---------------------------------------------------------------- memory: resource filter / profile
def _view_size() -> tuple[int, int]:
    m = re.fullmatch(r"\s*(\d{3,4})\s*[xX*]\s*(\d{3,4})\s*", os.environ.get("OG_DY_VIEW") or "")
    return (int(m.group(1)), int(m.group(2))) if m else (1440, 900)


VIEW_SIZE = _view_size()
# Sub-resources the hidden signer never needs (``OG_DY_BLOCK`` = comma list of image,media,font,css
# or "none"). Default: video / audio only. Blocking covers and fonts too saved no memory at all
# (measured, docs/dy_service_memory.md: the renderer's 0.6-1.3 GB is the page's script heap, not
# images), so they stay allowed to keep the page as close to a real browser as possible.
BLOCK_DEFAULT = "media"
_MEDIA_URL = re.compile(r"(douyinvod\.com|/aweme/v1/play/|\.mp4(\?|$)|\.m4[as](\?|$)|\.mp3(\?|$)"
                        r"|mime_type=video)", re.I)


def blocked_kinds() -> set[str]:
    raw = os.environ.get("OG_DY_BLOCK")
    raw = BLOCK_DEFAULT if raw is None else raw
    if raw.strip().lower() in ("", "0", "none", "off", "no", "false"):
        return set()
    return {k.strip().lower() for k in raw.split(",") if k.strip()}


def _install_resource_filter(profile, log):
    """Block heavy sub-resources of the hidden page (``blocked_kinds()``). Returns the
    interceptor (the caller keeps the Python reference) or None."""
    kinds = blocked_kinds()
    if not kinds:
        return None
    try:
        from PySide6.QtWebEngineCore import QWebEngineUrlRequestInfo as Info, QWebEngineUrlRequestInterceptor
    except Exception as e:  # noqa: BLE001
        log(f"无法安装资源过滤（内存占用会更高）: {e}")
        return None
    RT = Info.ResourceType
    types = set()
    if "image" in kinds:
        types |= {RT.ResourceTypeImage, RT.ResourceTypeFavicon}
    if "media" in kinds:
        types |= {RT.ResourceTypeMedia}
    if "font" in kinds:
        types |= {RT.ResourceTypeFontResource}
    if "css" in kinds:
        types |= {RT.ResourceTypeStylesheet}
    media = "media" in kinds

    class _Filter(QWebEngineUrlRequestInterceptor):
        def __init__(self):
            super().__init__()
            self.counts: dict[str, int] = {}

        def interceptRequest(self, info):  # noqa: N802 (Qt API)
            try:
                rt = info.resourceType()
                if rt in types or (media and _MEDIA_URL.search(info.requestUrl().toString())):
                    info.block(True)
                    k = getattr(rt, "name", str(rt))
                    self.counts[k] = self.counts.get(k, 0) + 1
            except Exception:  # noqa: BLE001  (never let a filter error break the page)
                pass

    f = _Filter()
    profile.setUrlRequestInterceptor(f)
    return f


def _lighten_profile(profile, log) -> None:
    """Memory-only, small HTTP cache, no spellcheck (the profile is off-the-record anyway)."""
    try:
        from PySide6.QtWebEngineCore import QWebEngineProfile

        profile.setHttpCacheType(QWebEngineProfile.HttpCacheType.MemoryHttpCache)
        profile.setHttpCacheMaximumSize(int(_env_num("OG_DY_CACHE_MB", 16, int)) * 1024 * 1024)
        profile.setSpellCheckEnabled(False)
    except Exception as e:  # noqa: BLE001
        log(f"无法调整浏览器缓存设置: {e}")


# ====================================================================== QtWebEngine fallback
_JS_XHR = r"""
(function(){
  window.__og = window.__og || {};
  var id = %(id)s, url = %(url)s;
  window.__og[id] = null;
  try {
    var r = new XMLHttpRequest();
    r.open('GET', url);
    r.withCredentials = true;
    r.onload = function(){ window.__og[id] = {s: r.status, b: r.responseText || ''}; };
    r.onerror = function(){ window.__og[id] = {s: -1, b: ''}; };
    r.ontimeout = function(){ window.__og[id] = {s: -2, b: ''}; };
    r.send();
  } catch (e) { window.__og[id] = {s: -3, b: String(e)}; }
  return 1;
})()
"""

_JS_STATE = r"""
JSON.stringify({rs: document.readyState, t: document.title || '',
  sdk: !!(window.use && window.bdms),
  ua: navigator.userAgent, lang: navigator.language || 'zh-CN',
  cpu: navigator.hardwareConcurrency || 8, mem: navigator.deviceMemory || 8,
  sw: (window.screen && screen.width) || 1920, sh: (window.screen && screen.height) || 1080,
  stale: !!window.__ogStale,
  login: /(^|;\s*)(sessionid|sessionid_ss|passport_auth_status)=/.test(document.cookie)})
"""

# Installed at DocumentCreation in every douyin.com document (QWebEngineScript): records the
# bodies of the page's OWN listing requests (homepage / collection pages) so a scrolled page
# supplies works with the signature the page itself produced. Everything else is passed
# through untouched (verified: the SDK signature stays valid with the hooks in place).
# The page fires its first listing request while its security SDK is still registering
# with the server, which Douyin answers with "Sign Invalid" (measured: always in a fresh
# QtWebEngine document). Holding that XHR back until ``window.__ogReady`` (set by
# ``DyBrowser._load`` once the SDK is ready and settled) makes the very same request succeed.
_JS_HOOK = r"""
(function(){
  if (window.__ogHooked) return;
  window.__ogHooked = true;
  window.__ogCap = [];
  var PAT = /\/aweme\/v1\/web\/(aweme\/post|mix\/aweme)\//;
  function push(url, status, text) {
    var c = window.__ogCap;
    if (c.length >= 60) c.shift();
    c.push({u: String(url).slice(0, 400), s: status, b: text});
  }
  var of = window.fetch;
  if (of) {
    window.fetch = function(input) {
      var url = (typeof input === 'string') ? input : (input && input.url) || '';
      var p = of.apply(this, arguments);
      try {
        if (PAT.test(String(url))) p.then(function(r){
          try { r.clone().text().then(function(t){ push(url, r.status, t); }); } catch (e) {}
        }, function(){});
      } catch (e) {}
      return p;
    };
  }
  var oo = XMLHttpRequest.prototype.open, os_ = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function(m, url) { this.__ogUrl = url; return oo.apply(this, arguments); };
  XMLHttpRequest.prototype.send = function() {
    var x = this, listing = false;
    try {
      listing = PAT.test(String(x.__ogUrl));
      if (listing) x.addEventListener('loadend', function(){
        try { push(x.__ogUrl, x.status, x.responseText); } catch (e) {}
      });
    } catch (e) {}
    if (listing && !window.__ogReady) {
      var args = arguments, t0 = Date.now();
      var tick = function(){
        if (window.__ogReady || Date.now() - t0 > 60000) { try { os_.apply(x, args); } catch (e) {} }
        else setTimeout(tick, 150);
      };
      setTimeout(tick, 150);
      return;
    }
    return os_.apply(this, arguments);
  };
})();
"""

_JS_LIST_POP = r"""
(function(){ var c = window.__ogCap; if (!c) return null; return JSON.stringify(c.splice(0, c.length)); })()
"""

_JS_LIST_STATE = r"""
JSON.stringify({rs: document.readyState, t: document.title || '', sdk: !!(window.use && window.bdms),
  hooked: !!window.__ogHooked, cap: (window.__ogCap || []).length,
  captcha: (function(){
    if (/验证码|验证/.test(document.title || '')) return true;
    var els = document.querySelectorAll('#captcha_container, .captcha_verify_container, iframe[src*="captcha"], '
      + 'iframe[src*="verify"], [class*="captcha"], [id*="captcha"], [class*="verify-"]');
    for (var i = 0; i < els.length; i++) {
      var e = els[i], r = e.getBoundingClientRect(), cs = getComputedStyle(e);
      if (r.width > 100 && r.height > 100 && cs.visibility !== 'hidden' && cs.display !== 'none') return true;
    }
    return false;
  })(),
  nag: !!document.querySelector('[id^="login-full-panel"]'),
  wall: ((document.body && document.body.innerText) || '').indexOf(%(wall)s) >= 0,
  end: /暂时没有更多|没有更多了/.test((document.body && document.body.innerText) || '')})
"""

_JS_LIST_CLOSE_NAG = r"""
(function(){
  var panel = document.querySelector('[id^="login-full-panel"]');
  if (!panel) return 0;
  var svgs = panel.querySelectorAll('svg'), best = null, bt = 1e9;
  for (var i = 0; i < svgs.length; i++) {
    var r = svgs[i].getBoundingClientRect();
    if (r.width > 20 && r.width < 60 && r.height > 20 && r.height < 60 && r.top < bt) { best = svgs[i]; bt = r.top; }
  }
  if (!best) return 0;
  var p = best;
  for (var k = 0; k < 3 && p; k++) {
    p.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true})); p = p.parentElement;
  }
  return 1;
})()
"""

_JS_LIST_SCROLL = r"""
(function(){
  var els = document.querySelectorAll('*'), n = 0;
  for (var k = 0; k < els.length; k++) {
    var e = els[k], cs = getComputedStyle(e);
    if ((cs.overflowY === 'auto' || cs.overflowY === 'scroll') && e.scrollHeight > e.clientHeight + 100) {
      e.scrollTop = e.scrollHeight; e.dispatchEvent(new Event('scroll', {bubbles: true})); n++;
    }
  }
  window.scrollTo(0, document.documentElement.scrollHeight);
  window.dispatchEvent(new Event('scroll'));
  return n;
})()
"""


class DyBrowser:
    """Hidden QtWebEngine page used only as a request signer (loads a real douyin.com
    page in an off-the-record profile and issues XHRs from inside it, so Douyin's
    own SDKs add a_bogus / uifid / x-secsdk-web-signature). Must run in the main
    thread of the process."""

    HOME = HOME

    def __init__(self, ua: Optional[str] = None, proxy: Optional[str] = None,
                 cookiejar=None, log=None):
        self._log = log or (lambda m: None)
        try:
            qt_env_defaults()
            from PySide6.QtCore import QCoreApplication, Qt, QUrl, QEventLoop, QTimer, QByteArray
            from PySide6.QtNetwork import QNetworkCookie, QNetworkProxy
            from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile
            from PySide6.QtWebEngineWidgets import QWebEngineView
            from PySide6.QtWidgets import QApplication
        except Exception as e:  # noqa: BLE001
            raise BrowserUnavailable(f"缺少 QtWebEngine 组件 (PySide6-WebEngine): {e}") from e
        self._Q = dict(QUrl=QUrl, QEventLoop=QEventLoop, QTimer=QTimer)

        if QCoreApplication.instance() is None:
            QCoreApplication.setAttribute(Qt.AA_ShareOpenGLContexts)
            self._app = QApplication(["cozone-dy"])
        else:
            self._app = QCoreApplication.instance()

        if proxy:
            p = urlparse(proxy if "://" in proxy else "http://" + proxy)
            kind = QNetworkProxy.Socks5Proxy if p.scheme.startswith("socks") else QNetworkProxy.HttpProxy
            QNetworkProxy.setApplicationProxy(
                QNetworkProxy(kind, p.hostname or "", p.port or 0, p.username or "", p.password or ""))

        class _Page(QWebEnginePage):
            def javaScriptConsoleMessage(self, *a):  # silence page console
                pass

        self.profile = QWebEngineProfile()  # off-the-record: nothing persisted
        _lighten_profile(self.profile, self._log)
        self._filter = _install_resource_filter(self.profile, self._log)  # keep a reference (not owned by Qt)
        default_ua = self.profile.httpUserAgent()
        self.profile.setHttpUserAgent(ua or re.sub(r"QtWebEngine/\S+\s*", "", default_ua))
        self.profile.setHttpAcceptLanguage("zh-CN,zh;q=0.9")
        self.hooks_installed = False
        try:  # listing-capture hooks for the page-driven (scroll) listing, see _JS_HOOK
            from PySide6.QtWebEngineCore import QWebEngineScript

            sc = QWebEngineScript()
            sc.setName("og_listing_hook")
            sc.setSourceCode(_JS_HOOK)
            sc.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentCreation)
            sc.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
            sc.setRunsOnSubFrames(False)
            self.profile.scripts().insert(sc)
            self.hooks_installed = True
        except Exception as e:  # noqa: BLE001
            self._log(f"无法安装页面请求钩子（页面滚动列表不可用）: {e}")
        self.has_login_cookie = False
        if cookiejar is not None:
            store = self.profile.cookieStore()
            for ck in cookiejar:
                if "douyin" not in (ck.domain or "") and "bytedance" not in (ck.domain or ""):
                    continue
                qc = QNetworkCookie(QByteArray(ck.name.encode()), QByteArray((ck.value or "").encode()))
                qc.setDomain(ck.domain)
                qc.setPath(ck.path or "/")
                qc.setSecure(bool(ck.secure))
                store.setCookie(qc, QUrl("https://www.douyin.com/"))
                if ck.name in ("sessionid", "sessionid_ss"):
                    self.has_login_cookie = True

        self.view = QWebEngineView()
        self.page = _Page(self.profile, self.view)
        self.view.setPage(self.page)
        self.page.setAudioMuted(True)
        self.view.setAttribute(Qt.WA_DontShowOnScreen, True)
        self.view.resize(*VIEW_SIZE)
        self.view.show()
        self._seq = 0
        self.env: dict = {}
        self.ready_url = ""
        self._list: Optional[dict] = None  # state of the page-driven listing (list_begin … list_end)
        self._parked = ""  # set by release(): the page was blanked / frozen while the service idles
        # v0.12: the page's render process died ("<status> <exit code>"): every js() raises BrowserCrashed at once
        self.crashed = ""
        self._loops: list = []
        watch_renderer(self.page, self, self._log)
        # v0.13: the last memory reading (``memory``: after every signed request and listing batch)
        self.last_mem: dict = {}
        self.mem_reader = None          # pid -> private bytes (tests); None = private_bytes

    def memory(self) -> dict:
        """v0.13: ``{"mb": private memory of the page's render process, "cards": works the page shows}`` (None =
        unknown); never raises."""
        cards = None
        if not self.crashed:
            try:
                v = self.js(_JS_WORK_CARDS, 5)
                cards = int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None
            except Exception:  # noqa: BLE001 - (a page that just died: the next request says so)
                cards = None
        mb = None if self.crashed else renderer_mb(self.page, self.mem_reader)
        self.last_mem = {"mb": mb, "cards": cards}
        return self.last_mem

    # ------------------------------------------------------------ event loop
    def _run(self, loop) -> None:
        self._loops.append(loop)
        try:
            loop.exec()
        finally:
            self._loops.remove(loop)

    def wait(self, ms: int) -> None:
        if self.crashed:
            return
        loop = self._Q["QEventLoop"]()
        self._Q["QTimer"].singleShot(int(ms), loop.quit)
        self._run(loop)

    def js(self, code: str, timeout: float = 20):
        """Run ``code`` in the page; its result or None after ``timeout`` s.  v0.12: ``BrowserCrashed`` at once when the
        page's render process died (also while waiting)."""
        if self.crashed:
            raise BrowserCrashed()
        res = {}
        loop = self._Q["QEventLoop"]()

        def cb(v):
            res["v"] = v
            loop.quit()

        self.page.runJavaScript(code, 0, cb)
        self._Q["QTimer"].singleShot(int(timeout * 1000), loop.quit)
        self._run(loop)
        if self.crashed and "v" not in res:
            raise BrowserCrashed()
        return res.get("v")

    # ------------------------------------------------------------ navigation
    def open(self, url: str, timeout: float = 45) -> dict:
        """Load a douyin.com page and wait until its signing SDKs are ready."""
        if self.ready_url == url and self.env:
            return self.env
        return self._load(url, timeout)

    def _load(self, url: str, timeout: float = 45, settle_ms: int = 2500) -> dict:
        """Always (re)load ``url``; returns the page state once its signing SDKs are ready."""
        self._unpark()
        self.js("window.__ogStale = 1", 2)  # marks the current document so its state is not mistaken for the new one
        self.ready_url, self.env = "", {}
        self.page.load(self._Q["QUrl"](url))
        t0 = time.monotonic()
        st: dict = {}
        while time.monotonic() - t0 < timeout:
            self.wait(500)
            raw = self.js(_JS_STATE, 5)
            try:
                st = json.loads(raw) if raw else {}
            except ValueError:
                st = {}
            if st.get("stale"):
                continue
            if "验证码" in st.get("t", ""):
                if time.monotonic() - t0 > 20:
                    raise CaptchaRequired(CAPTCHA_MSG)   # a human has to solve the slider (NeedLogin in the engine)
                continue
            if st.get("sdk") and st.get("t"):
                self.wait(settle_ms)  # let secsdk/bdms finish their own init requests
                self.js("window.__ogReady = true", 2)  # releases the page's own listing request (see _JS_HOOK)
                self.env = st
                self.ready_url = url
                return st
        raise RuntimeError("抖音页面加载超时（网络或代理问题？）")

    # ------------------------------------------------------------ page-driven listing (scroll)
    # The anonymous listing API stops after ~44 works. ``list_begin`` loads the real user /
    # collection page (its own first listing request is captured by _JS_HOOK), ``list_next``
    # scrolls to the bottom so the page itself requests the following pages with its own
    # signature, ``list_end`` releases the state. Batches: {items, has_more, captcha, login_wall}.
    def _list_js(self, code: str, timeout: float = 5):
        raw = self.js(code, timeout)
        try:
            return json.loads(raw) if raw else None
        except ValueError:
            return None

    def _list_state(self) -> dict:
        return self._list_js(_JS_LIST_STATE % {"wall": json.dumps(LOGIN_WALL_TEXT)}) or {}

    def _list_pop(self) -> dict:
        """Collect the listing responses the page received since the last call."""
        out = {"items": [], "has_more": None, "fails": 0, "pages": 0}
        st = self._list or {}
        for c in self._list_js(_JS_LIST_POP, 5) or []:
            body = c.get("b") or ""
            if int(c.get("s") or 0) != 200 or not body.lstrip().startswith("{"):
                out["fails"] += 1
                self._log(f"页面自身的作品列表请求失败: HTTP {c.get('s')} {body.strip()[:60]}")
                continue
            try:
                d = json.loads(body)
            except ValueError:
                out["fails"] += 1
                continue
            out["pages"] += 1
            st["pages"] = st.get("pages", 0) + 1
            for aw in d.get("aweme_list") or []:
                aid = str(aw.get("aweme_id") or "")
                if aid and aid not in st.setdefault("seen", set()):
                    st["seen"].add(aid)
                    out["items"].append(aw)
            out["has_more"] = bool(d.get("has_more"))
        return out

    def _list_batch(self, pop: dict, state: dict, **extra) -> dict:
        has_more = pop["has_more"] if pop["has_more"] is not None else True
        b = {"items": pop["items"], "has_more": has_more, "captcha": False,
             "login_wall": bool(state.get("wall")), "end": bool(state.get("end")),
             "pages": (self._list or {}).get("pages", 0)}
        b.update(extra)
        b["mem"] = dict(self.memory())          # v0.13: logged per batch (task log, dy_service.log)
        return b

    def list_begin(self, url: str, kind: str = "user", timeout: float = 45) -> dict:
        """Open ``url`` with the capture hooks and return its first listing batch."""
        if not self.hooks_installed:
            raise RuntimeError("当前浏览器内核不支持页面请求钩子，无法用页面滚动加载列表")
        self._list = {"url": url, "kind": kind, "seen": set(), "pages": 0, "started": time.monotonic()}
        last = ""
        for attempt in range(1, max(1, LIST_OPEN_RELOADS) + 1):
            if attempt > 1:
                self._log(f"页面自身的作品列表请求失败（{last}），重新加载页面 {attempt}/{LIST_OPEN_RELOADS}")
            self._load(url, timeout)  # the page's own first listing request is released by _load
            t0 = time.monotonic()
            pop = {"items": [], "has_more": None, "fails": 0, "pages": 0}
            while time.monotonic() - t0 < LIST_FIRST_PAGE_WAIT:
                self.wait(400)
                p = self._list_pop()
                pop["items"] += p["items"]
                pop["fails"] += p["fails"]
                pop["pages"] += p["pages"]
                if p["has_more"] is not None:
                    pop["has_more"] = p["has_more"]
                if pop["pages"] or pop["fails"]:
                    break
            state = self._list_state()
            if state.get("captcha"):
                raise CaptchaRequired(CAPTCHA_MSG)
            if pop["pages"]:
                self.wait(800)  # the SPA renders the grid, then decides whether it wants a next page
                state = self._list_state()
                return self._list_batch(pop, state)
            last = "签名无效" if pop["fails"] else "页面没有请求作品列表"
            if not pop["fails"]:
                break  # nothing to retry: the page did not ask for a listing at all
        # no first page from the page itself: let the scroll attempts decide (idle -> has_more False)
        self._log(f"未捕获到页面自身的作品列表（{last}），尝试直接滚动")
        return self._list_batch({"items": [], "has_more": None, "fails": 0, "pages": 0}, self._list_state())

    def list_next(self) -> dict:
        """Scroll to the bottom until the page loads another listing page (or gives up)."""
        if self._list is None:
            raise RuntimeError("未开始页面滚动列表（请先调用 list_begin）")
        pop = {"items": [], "has_more": None, "fails": 0, "pages": 0}
        for attempt in range(1, max(1, SCROLL_IDLE_MAX) + 1):
            state = self._list_state()
            if state.get("captcha"):
                raise CaptchaRequired(CAPTCHA_MSG)
            if state.get("nag"):
                self.js(_JS_LIST_CLOSE_NAG, 5)  # "登录后免费畅享高清视频" overlay: just close it
            self.js(_JS_LIST_SCROLL, 5)
            jitter = random.randint(0, max(0, SCROLL_JITTER_MS)) if self.has_login_cookie else 0
            self.wait(SCROLL_WAIT_MS + jitter)
            p = self._list_pop()
            pop["items"] += p["items"]
            pop["fails"] += p["fails"]
            pop["pages"] += p["pages"]
            if p["has_more"] is not None:
                pop["has_more"] = p["has_more"]
            if pop["pages"]:
                return self._list_batch(pop, self._list_state(), scrolls=attempt)
            state = self._list_state()
            if state.get("captcha"):
                raise CaptchaRequired(CAPTCHA_MSG)
            if state.get("wall") or (state.get("end") and attempt >= 2):
                return self._list_batch(pop, state, has_more=False, scrolls=attempt)
        return self._list_batch(pop, {}, has_more=False, idle=True, scrolls=SCROLL_IDLE_MAX)

    def list_end(self) -> None:
        self._list = None
        try:
            self.js(_JS_LIST_POP, 3)
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------ API
    def base_params(self) -> dict:
        e = self.env or {}
        ua = e.get("ua", "")
        m = re.search(r"Chrome/([\d.]+)", ua)
        ver = m.group(1) if m else "140.0.0.0"
        return {
            "device_platform": "webapp", "aid": "6383", "channel": "channel_pc_web",
            "update_version_code": "170400", "pc_client_type": "1", "pc_libra_divert": "Windows",
            "support_h265": "0", "support_dash": "0", "cpu_core_num": str(e.get("cpu", 8)),
            "version_code": "290100", "version_name": "29.1.0", "cookie_enabled": "true",
            "screen_width": str(e.get("sw", 1920)), "screen_height": str(e.get("sh", 1080)),
            "browser_language": e.get("lang", "zh-CN"), "browser_platform": "Win32",
            "browser_name": "Chrome", "browser_version": ver, "browser_online": "true",
            "engine_name": "Blink", "engine_version": ver, "os_name": "Windows", "os_version": "10",
            "device_memory": str(e.get("mem", 8)), "platform": "PC", "downlink": "10",
            "effective_type": "4g", "round_trip_time": "50",
        }

    api_timeout = 30.0

    def get_json(self, path: str, params: dict, timeout: float = 0, retries: int = 3) -> Optional[dict]:
        """GET a same-origin API path from inside the page. Returns parsed JSON,
        {} for an empty 200 body (= anonymous / risk-control refusal), or raises.  v0.13: the page's memory is
        read after it (``last_mem``)."""
        try:
            return self._get_json(path, params, timeout, retries)
        finally:
            self.memory()

    def _get_json(self, path: str, params: dict, timeout: float = 0, retries: int = 3) -> Optional[dict]:
        timeout = timeout or self.api_timeout
        q = dict(params)
        full = dict(self.base_params())
        full.update(q)
        url = path + "?" + urlencode(full)
        last = ""
        for attempt in range(1, retries + 1):
            self._seq += 1
            rid = f"r{self._seq}"
            self.js(_JS_XHR % {"id": json.dumps(rid), "url": json.dumps(url)}, 10)
            t0 = time.monotonic()
            out = None
            while time.monotonic() - t0 < timeout:
                self.wait(300)
                raw = self.js(f"window.__og && window.__og.{rid} ? JSON.stringify(window.__og.{rid}) : null", 10)
                if raw:
                    out = json.loads(raw)
                    self.js(f"delete window.__og.{rid}", 5)
                    break
            if out is None:
                last = "请求超时"
                continue
            s, body = out.get("s"), out.get("b") or ""
            if s == 200 and body.strip().startswith("{"):
                return json.loads(body)
            if s == 200 and not body.strip():
                return {}
            last = f"HTTP {s} {body[:80]}"
            self._log(f"抖音接口重试 {attempt}/{retries}: {last}")
            self.wait(1500 * attempt)
        raise RuntimeError(f"抖音接口请求失败: {last}")

    def release(self, mode: str = "blank") -> None:
        """Make the idle signer light without closing it; the next ``open`` reloads the page.
        ``blank``: navigate to about:blank and drop the HTTP cache; ``freeze`` / ``discard``:
        QWebEnginePage lifecycle states (Qt >= 5.14)."""
        self._list = None
        self.ready_url, self.env = "", {}
        LS = type(self.page).LifecycleState
        if mode in ("freeze", "discard"):
            try:
                if self.page.lifecycleState() != LS.Active:
                    return
                self.view.hide()  # Qt refuses Frozen / Discarded for a visible page
                self.page.setLifecycleState(LS.Frozen)
                if mode == "discard":
                    self.page.setLifecycleState(LS.Discarded)
                self._parked = mode
                if self.page.lifecycleState() == LS.Active:
                    raise RuntimeError("页面仍为 Active")
                return
            except Exception as e:  # noqa: BLE001
                self._log(f"无法冻结页面（{e}），改为打开空白页")
        self.page.load(self._Q["QUrl"]("about:blank"))
        self.wait(300)
        try:
            self.profile.clearHttpCache()
        except Exception:  # noqa: BLE001
            pass
        self._parked = "blank"

    def _unpark(self) -> None:
        if getattr(self, "_parked", ""):
            try:
                LS = type(self.page).LifecycleState
                if self.page.lifecycleState() != LS.Active:
                    self.page.setLifecycleState(LS.Active)
            except Exception:  # noqa: BLE001
                pass
            if not self.view.isVisible():
                self.view.show()
            self._parked = ""

    def close(self) -> None:
        try:
            self.page.deleteLater()
            self.view.deleteLater()
            self._settle(200)
            self.profile.deleteLater()
            self._settle(100)
        except Exception:  # noqa: BLE001
            pass

    def _settle(self, ms: int) -> None:
        """Let Qt delete the page (also after a crash, when ``wait`` returns at once)."""
        loop = self._Q["QEventLoop"]()
        self._Q["QTimer"].singleShot(int(ms), loop.quit)
        loop.exec()
