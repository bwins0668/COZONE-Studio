"""小红书 profile listing in a hidden QtWebEngine page (full build only).

The profile page renders the newest ~30 notes itself (``window.__INITIAL_STATE__``); every further page comes
from ``/api/sns/web/v1/user_posted``, which the page signs on its own (x-s / x-t / x-s-common).  Like Douyin's
page-driven listing (``dy_sign.DyBrowser.list_*``), ``XhsBrowser`` loads the real profile page with the user's
login cookies, records the page's own ``user_posted`` / ``user/me`` answers with fetch / XHR hooks injected at
document creation, and scrolls to the bottom so the page asks for the next page.  Nothing is signed here.

Measured 2026-11-02 (anonymous, one public profile, from a Japanese network): the browser is sent to
www.rednote.com and the API answers from webapi.rednote.com; a visitor (guest session from ``login/activate``)
gets one ``user_posted`` page with every ``note_id`` blank, ``has_more: false`` and 「登录即可查看 Ta 的笔记」.
So the engine uses this only with login cookies.  The logged-in path has not run against the real site (no
account may be used): it follows the anonymous protocol and logs every refusal.

v0.11: one listing runs at most ``LIST_TIMEOUT`` seconds from ``list_begin`` (20 min, like Douyin's logged-in
scroll budget): ``list_next`` then returns ``Batch(timed_out=True)`` without scrolling.  Every captured answer is
also kept as a structure-only sample (engines/capture.py: keys, types, list lengths -- never a value).
v0.12: a render process that dies (out of memory, killed: ``renderProcessTerminated``) ends the listing within
seconds with ``Batch(crashed=True)`` (the engine says ``dy_sign.BROWSER_CRASHED``, an interruption - never a login
problem); the next ``list_begin`` loads the page in a new render process.
v0.13: every batch carries the page's memory (``Batch.mem``: the render process's private memory, the note cards in the
page; ``memory``), which the engine logs; once the renderer is above ``MEM_CAP_MB`` (2.5 GB, ``OG_XHS_MEM_CAP_MB``)
``list_next`` stops scrolling (``Batch(mem_full=True)``): the engine ends the listing at its depth like the time cap.
"""
from __future__ import annotations

import json
import random
import time
from dataclasses import dataclass, field
from typing import Iterable, Optional
from urllib.parse import urlsplit

from . import capture
from . import xiaohongshu_parse as X
from .dy_sign import BrowserCrashed, _env_num, renderer_mb, watch_renderer

SCROLL_WAIT_MS = _env_num("OG_XHS_SCROLL_WAIT_MS", 2200, int)   # pause after each scroll-to-bottom (+ jitter)
SCROLL_IDLE_MAX = _env_num("OG_XHS_SCROLL_IDLE", 6, int)        # scrolls without a new page -> give up
SETTLE_MS = _env_num("OG_XHS_SETTLE_MS", 2500, int)             # after the page loaded: its own first requests
LIST_TIMEOUT = _env_num("OG_XHS_LIST_TIMEOUT", 1200.0)          # s: one whole-profile listing at most (v0.11)
# v0.13: a renderer above this many MB stops the scrolling (a depth cut like LIST_TIMEOUT; 0 = never)
MEM_CAP_MB = _env_num("OG_XHS_MEM_CAP_MB", 2560.0)
_JS_CARDS = "document.querySelectorAll('section.note-item').length"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/140.0.0.0 Safari/537.36")

# Records the page's own answers (everything else passes through untouched).
_JS_HOOK = r"""
(function(){
  if (window.__ogHooked) return;
  window.__ogHooked = true;
  window.__ogCap = [];
  var PAT = /\/api\/sns\/web\/(v1\/user_posted|v2\/user\/me|v1\/user\/otherinfo)(\?|$)/;
  function push(url, status, text) {
    var c = window.__ogCap;
    if (c.length >= 60) c.shift();
    c.push({u: String(url).slice(0, 500), s: status, b: String(text || '')});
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
    var x = this;
    try {
      if (PAT.test(String(x.__ogUrl))) x.addEventListener('loadend', function(){
        try { push(x.__ogUrl, x.status, x.responseText); } catch (e) {}
      });
    } catch (e) {}
    return os_.apply(this, arguments);
  };
})();
"""

_JS_STATE = r"""
JSON.stringify({rs: document.readyState, href: location.href, t: document.title || '',
  hooked: !!window.__ogHooked, stale: !!window.__ogStale,
  st: (function(){ var s = document.scripts;
    for (var i = 0; i < s.length; i++) if ((s[i].textContent || '').indexOf('__INITIAL_STATE__') >= 0) return true;
    return false; })(),
  cards: document.querySelectorAll('section.note-item').length,
  wall: /登录即可查看|登录后查看/.test(((document.body && document.body.innerText) || '').slice(0, 3000))})
"""

_JS_STATE_TEXT = r"""
(function(){ var s = document.scripts;
  for (var i = 0; i < s.length; i++) { var t = s[i].textContent || '';
    if (t.indexOf('window.__INITIAL_STATE__') >= 0) return t; }
  return ''; })()
"""

_JS_POP = r"""
(function(){ var c = window.__ogCap; if (!c) return null; return JSON.stringify(c.splice(0, c.length)); })()
"""

_JS_SCROLL = r"""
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


@dataclass
class Batch:
    """What one list_begin / list_next step found."""
    cards: list = field(default_factory=list)      # new X.Card with a real note id (deduplicated)
    masked: int = 0                                 # cards whose id the site blanked (visitor)
    has_more: Optional[bool] = None
    profile: Optional[X.Profile] = None             # list_begin only: the page's own profile data
    guest: Optional[bool] = None                    # the page's user/me says visitor (True) / logged in (False)
    me: str = ""                                    # nickname of the logged-in user (user/me)
    issue: Optional[X.PageIssue] = None             # redirect / API refusal
    url: str = ""                                   # where the page ended up
    pages: int = 0                                  # user_posted answers seen so far (whole session)
    idle: bool = False                              # scrolled SCROLL_IDLE_MAX times without a new page
    timed_out: bool = False                         # LIST_TIMEOUT reached: list_next did not scroll any more
    crashed: bool = False                           # v0.12: the page's render process died (has_more False)
    mem: dict = field(default_factory=dict)         # v0.13: {"mb": renderer private memory, "cards": cards in the page}
    mem_full: bool = False                          # v0.13: the renderer passed MEM_CAP_MB: no more scrolling


def _endpoint_of(url: str) -> str:
    """``user_posted`` / ``user_me`` / ``user_otherinfo`` for a captured API URL (the URL itself is never kept)."""
    for key, name in (("user_posted", "user_posted"), ("/user/me", "user_me"), ("/user/otherinfo", "user_otherinfo")):
        if key in (url or ""):
            return name
    return "api"


def url_allowed(url: str, hosts: Iterable[str] = X.SITE_HOSTS) -> bool:
    try:
        u = urlsplit(str(url or ""))
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    return u.scheme in ("http", "https") and any(host == d or host.endswith("." + d) for d in hosts)


def cookie_dicts(cookies, hosts: Iterable[str] = X.SITE_HOSTS) -> list[dict]:
    """The xiaohongshu.com / rednote.com cookies of a jar as plain dicts (values stay in memory only)."""
    out = []
    for c in cookies or ():
        dom = (getattr(c, "domain", "") or "").strip()
        if not dom or not X.is_host(dom.lstrip(".").lower(), tuple(hosts)):
            continue
        out.append({"name": c.name, "value": c.value or "", "domain": dom, "path": getattr(c, "path", "/") or "/",
                    "secure": bool(getattr(c, "secure", False))})
    return out


class XhsBrowser:
    """Hidden QtWebEngine page that lists a profile by scrolling it (main thread of the process only).

    ``allow_hosts``: the only hosts it may open (tests point it at a local fake site)."""

    def __init__(self, cookies: Optional[list] = None, proxy: Optional[str] = None, log=None,
                 allow_hosts: Iterable[str] = X.SITE_HOSTS, capture_shapes: bool = True):
        from .dy_sign import (VIEW_SIZE, BrowserUnavailable, _install_resource_filter, _lighten_profile,
                              qt_env_defaults)

        self._log = log or (lambda m: None)
        self.allow_hosts = tuple(allow_hosts)
        self.capture_shapes = bool(capture_shapes)   # structure-only samples of the answers (engines/capture.py)
        self._deadline = 0.0                         # monotonic end of the current listing (LIST_TIMEOUT)
        try:
            qt_env_defaults()
            import PySide6.QtWebEngineWidgets  # noqa: F401  (must precede QApplication)
            from PySide6.QtCore import QByteArray, QCoreApplication, QEventLoop, Qt, QTimer, QUrl
            from PySide6.QtNetwork import QNetworkCookie, QNetworkProxy
            from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile, QWebEngineScript
            from PySide6.QtWebEngineWidgets import QWebEngineView
            from PySide6.QtWidgets import QApplication
        except Exception as e:  # noqa: BLE001
            raise BrowserUnavailable(f"缺少 QtWebEngine 组件 (PySide6-WebEngine): {e}") from e
        self._Q = dict(QUrl=QUrl, QEventLoop=QEventLoop, QTimer=QTimer)
        if QCoreApplication.instance() is None:
            QCoreApplication.setAttribute(Qt.AA_ShareOpenGLContexts)
            self._app = QApplication(["cozone-xhs"])
        else:
            self._app = QCoreApplication.instance()
        if proxy:
            from urllib.parse import urlparse

            p = urlparse(proxy if "://" in proxy else "http://" + proxy)
            kind = QNetworkProxy.Socks5Proxy if p.scheme.startswith("socks") else QNetworkProxy.HttpProxy
            QNetworkProxy.setApplicationProxy(
                QNetworkProxy(kind, p.hostname or "", p.port or 0, p.username or "", p.password or ""))

        class _Page(QWebEnginePage):
            def javaScriptConsoleMessage(self, *a):  # silence the page console
                pass

        self.profile = QWebEngineProfile()          # off-the-record: nothing is written to disk
        _lighten_profile(self.profile, self._log)
        self._filter = _install_resource_filter(self.profile, self._log)   # videos are never loaded
        self.profile.setHttpUserAgent(UA)
        self.profile.setHttpAcceptLanguage("zh-CN,zh;q=0.9")
        sc = QWebEngineScript()
        sc.setName("og_xhs_hook")
        sc.setSourceCode(_JS_HOOK)
        sc.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentCreation)
        sc.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
        sc.setRunsOnSubFrames(False)
        self.profile.scripts().insert(sc)
        store = self.profile.cookieStore()
        self.n_cookies = 0
        for ck in cookies or ():
            dom = ck["domain"]
            if not dom:
                continue
            # a domain cookie (".rednote.com") is set from its www site; a host cookie ("edith.xiaohongshu.com")
            # from that host itself, or the store would refuse it
            site = X.site_of_host(dom) if dom.startswith(".") else ""
            site = site or (("https://" if X.site_of_host(dom) else "http://") + dom.lstrip("."))
            qc = QNetworkCookie(QByteArray(ck["name"].encode()), QByteArray((ck["value"] or "").encode()))
            qc.setDomain(dom)
            qc.setPath(ck.get("path") or "/")
            qc.setSecure(bool(ck.get("secure")))
            store.setCookie(qc, QUrl(site + "/"))
            self.n_cookies += 1
        self.view = QWebEngineView()
        self.page = _Page(self.profile, self.view)
        self.view.setPage(self.page)
        self._load_error: Optional[X.PageIssue] = None
        try:   # the main document's HTTP error (e.g. 500 for a session the site rejects) shows Chromium's own
            self.page.loadingChanged.connect(self._on_loading)      # error page: report it at once
        except Exception:  # noqa: BLE001 - Qt < 6.2: the load just times out
            pass
        self.page.setAudioMuted(True)
        self.view.setAttribute(Qt.WA_DontShowOnScreen, True)
        self.view.resize(*VIEW_SIZE)
        self.view.show()
        self._seen: set[str] = set()
        self._pages = 0
        self._guest: Optional[bool] = None
        self._me = ""
        self._other: Optional[X.Profile] = None     # the page's own user/otherinfo answer
        self.crashed = ""                           # v0.12: "<status> <exit code>" once the render process died
        self._loops: list = []
        watch_renderer(self.page, self, self._log)
        self.last_mem: dict = {}                    # v0.13: the last memory reading (``memory``)
        self.mem_reader = None                      # pid -> private bytes (tests); None = dy_sign.private_bytes

    def memory(self) -> dict:
        """v0.13: ``{"mb": private memory of the render process, "cards": note cards in the page}`` (None = unknown);
        never raises."""
        cards = None
        if not self.crashed:
            try:
                v = self.js(_JS_CARDS, 5)
                cards = int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None
            except Exception:  # noqa: BLE001 - (a page that just died: the next call says so)
                cards = None
        mb = None if self.crashed else renderer_mb(self.page, self.mem_reader)
        self.last_mem = {"mb": mb, "cards": cards}
        return self.last_mem

    def _with_mem(self, b: "Batch") -> "Batch":
        if not b.crashed:
            b.mem = dict(self.memory())
        return b

    def _on_loading(self, info) -> None:
        try:
            if info.status().name != "LoadFailedStatus":
                return
            code, domain = int(info.errorCode()), str(info.errorDomain())
            if "HttpStatusCode" in domain:
                self._load_error = X.issue_from_status(code) or X.PageIssue("server", str(code))
                if code == 461:
                    self._load_error = X.PageIssue("captcha", "461", "需要安全验证")
            elif code not in (0, -3) and "Internal" not in domain:      # -3 ERR_ABORTED: replaced by a newer load
                self._load_error = X.PageIssue("server", "net", f"{info.errorString()} ({code})")
            if self._load_error is not None:
                self._log(f"小红书页面加载失败：{info.url().toString()[:80]} {domain} {code}")
        except Exception:  # noqa: BLE001 - never let a signal handler break the page
            pass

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

    def js(self, code: str, timeout: float = 15):
        """``code``'s result in the page, None after ``timeout`` s; v0.12: ``BrowserCrashed`` at once when the render
        process died (also while waiting)."""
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

    def _json(self, code: str, timeout: float = 10):
        raw = self.js(code, timeout)
        try:
            return json.loads(raw) if raw else None
        except (TypeError, ValueError):
            return None

    # ------------------------------------------------------------ captured answers
    def _pop(self, b: Batch) -> None:
        """Fold the answers the page received since the last call into ``b``.  A refusal followed by an answer
        with data (the page retried) does not count."""
        ok = 0
        for c in self._json(_JS_POP) or []:
            url, status, text = str(c.get("u") or ""), int(c.get("s") or 0), c.get("b") or ""
            try:
                body = json.loads(text) if text.strip().startswith("{") else None
            except ValueError:
                body = None
            if self.capture_shapes:
                capture.record("xiaohongshu", _endpoint_of(url), status, body)
            if "/user/me" in url:
                me = X.me_answer(status, body)
                if me is not None:
                    self._guest, self._me = me["guest"], me["nickname"] or self._me
                continue
            if "/user/otherinfo" in url:
                self._other = X.profile_from_otherinfo(status, body) or self._other
                continue
            pg = X.posted_page(status, body)
            if pg.issue is not None:
                self._log(f"小红书笔记列表接口拒绝：{pg.issue.kind} {pg.issue.code} {pg.issue.msg}".rstrip())
                b.issue = b.issue or pg.issue
                continue
            ok += 1
            self._pages += 1
            for card in pg.cards:
                if not card.note_id:
                    b.masked += 1
                elif card.note_id not in self._seen:
                    self._seen.add(card.note_id)
                    b.cards.append(card)
            b.has_more = pg.has_more
        if ok and b.issue is not None and b.issue.kind in ("login", "empty", "server"):
            b.issue = None
        b.guest, b.me, b.pages = self._guest, self._me, self._pages

    def _state(self) -> dict:
        return self._json(_JS_STATE) or {}

    # ------------------------------------------------------------ listing
    def _crashed_batch(self) -> Batch:
        b = Batch(crashed=True, has_more=False)
        b.guest, b.me, b.pages = self._guest, self._me, self._pages
        self._log(f"小红书页面的浏览器进程已退出（{self.crashed}），停止翻页")
        return b

    def list_begin(self, url: str, timeout: float = 45) -> Batch:
        """Open the profile page; returns its own (server-rendered) cards plus any page it already asked for.
        v0.12: ``Batch(crashed=True)`` when the render process dies meanwhile."""
        if not url_allowed(url, self.allow_hosts):
            raise ValueError(f"只能打开小红书页面: {url[:80]}")
        try:
            return self._with_mem(self._begin(url, timeout))
        except BrowserCrashed:
            return self._crashed_batch()

    def _begin(self, url: str, timeout: float) -> Batch:
        self._seen.clear()
        self._pages, self._guest, self._me, self._other = 0, None, "", None
        self._deadline = time.monotonic() + float(LIST_TIMEOUT)
        dead, self.crashed = bool(self.crashed), ""   # a new load gets a new render process
        if not dead:
            self.js("window.__ogStale = 1", 2)
        self._load_error = None
        self.page.load(self._Q["QUrl"](url))
        b = Batch()
        t0 = time.monotonic()
        st: dict = {}
        while time.monotonic() - t0 < timeout:
            self.wait(500)
            if self._load_error is not None:
                b.issue, b.url = self._load_error, url
                return b
            st = self._state()
            if not st or st.get("stale"):
                continue
            issue = X.classify_final_url(st.get("href") or "")
            if issue is not None:                   # sent to the login / captcha / 404 page
                b.issue, b.url = issue, st.get("href") or ""
                return b
            if st.get("rs") == "complete" and st.get("st"):
                break
        else:
            b.url = st.get("href") or ""
            data = "有" if st.get("st") else "无"
            b.issue = X.PageIssue("empty", msg=f"页面加载超时（{b.url[:100]}，readyState={st.get('rs')}，"
                                               f"页面数据={data}，标题={st.get('t', '')[:40]}）")
            self._log(f"小红书主页加载超时：{b.issue.msg}")
            return b
        b.url = st.get("href") or ""
        state = X.extract_state(self.js(_JS_STATE_TEXT, 15) or "")
        uid = X.profile_target(b.url) or X.profile_target(url)
        b.profile = X.profile_from_state(state, uid)
        logged = X.state_logged_in(state)
        if logged is not None:
            self._guest = not logged               # the page's own user/me answer (below) has the last word
        if b.profile is not None:
            for card in b.profile.cards:
                if card.note_id and card.note_id not in self._seen:
                    self._seen.add(card.note_id)
                    b.cards.append(card)
                elif not card.note_id:
                    b.masked += 1
            b.has_more = b.profile.has_more
        self.wait(SETTLE_MS)                       # the page's own user/me / otherinfo (and maybe a user_posted)
        self._pop(b)
        other = self._other
        if other is not None:                      # the page's state had no profile data: the API answer has it
            if b.profile is None:
                b.profile = X.Profile(user_id=uid, nickname=other.nickname, red_id=other.red_id, posted=other.posted)
            else:
                b.profile.nickname = b.profile.nickname or other.nickname
                b.profile.posted = b.profile.posted if b.profile.posted is not None else other.posted
        if b.has_more is None and st.get("wall"):
            b.has_more = False
        return b

    def list_next(self) -> Batch:
        """Scroll to the bottom until the page loads another page of notes (or gives up).  Past the listing's
        ``LIST_TIMEOUT`` nothing is scrolled any more: ``Batch(timed_out=True, has_more=False)``.  v0.12:
        ``Batch(crashed=True)`` as soon as the render process died.  v0.13: ``Batch(mem_full=True, has_more=False)``
        once the last reading was above ``MEM_CAP_MB``; every batch carries its reading (``mem``)."""
        try:
            return self._with_mem(self._next())
        except BrowserCrashed:
            return self._crashed_batch()

    def _next(self) -> Batch:
        b = Batch()
        if self._deadline and time.monotonic() >= self._deadline:
            b.timed_out, b.has_more = True, False
            b.guest, b.me, b.pages = self._guest, self._me, self._pages
            self._log(f"小红书整页列表已运行 {LIST_TIMEOUT / 60:g} 分钟，停止翻页")
            return b
        mb = (self.last_mem or {}).get("mb")
        if MEM_CAP_MB > 0 and isinstance(mb, (int, float)) and mb >= MEM_CAP_MB:
            b.mem_full, b.has_more = True, False
            b.guest, b.me, b.pages = self._guest, self._me, self._pages
            self._log(f"小红书页面的浏览器进程已用 {mb:.0f} MB 内存（上限 {MEM_CAP_MB:.0f} MB），停止翻页")
            return b
        for _ in range(max(1, SCROLL_IDLE_MAX)):
            st = self._state()
            issue = X.classify_final_url(st.get("href") or "")
            if issue is not None:
                b.issue, b.url = issue, st.get("href") or ""
                return b
            self.js(_JS_SCROLL, 10)
            self.wait(SCROLL_WAIT_MS + random.randint(0, 1200))
            before = self._pages
            self._pop(b)
            if self._pages > before or b.issue is not None:
                b.url = st.get("href") or ""
                return b
        b.idle, b.has_more = True, False
        return b

    def list_end(self) -> None:
        try:
            self.js(_JS_POP, 3)
        except Exception:  # noqa: BLE001
            pass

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
