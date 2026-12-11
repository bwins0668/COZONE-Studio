"""Built-in login helper.

Opens the platform's login page in an embedded browser. After the user logs in,
the cookies are exported to %APPDATA%\\COZONE\\cookies\\<platform>.txt
(Netscape format), which engines pick up automatically ("auto" cookie mode).
The user never has to copy cookies by hand.

The "lite" build ships without QtWebEngine. QtWebEngine is therefore imported
lazily; when it is missing, ``LoginBrowser(platform, parent).exec()`` shows a
dialog that explains how to provide a cookies.txt instead and lets the user
pick one straight into ``settings.cookies[platform]``.

v0.11:

* every platform has its own browser profile and storage directory (``<app_dir>/webprofiles/<platform>``), so
  退出登录 forgets only that platform.  The v0.10 profile shared by all platforms (``<app_dir>/webprofile``) is no
  longer used; a platform whose new profile does not exist yet starts from its exported cookies.txt (so an
  existing login keeps showing in the window), and 退出登录 also removes the old shared directory.
* the window tells who is logged in before anything is saved: 小红书 from the page state's ``user.loggedIn`` /
  the page's own ``user/me`` answer, B站 from ``x/web-interface/nav`` (isLogin / uname), 抖音 from the page's own
  data or its account endpoint (without an answer the ``sessionid`` cookie decides and the login is marked
  「未确认」).  A visitor never overwrites an existing export; the export is written atomically; nickname, save
  time and user agent go to ``cookies/<platform>.meta.json`` (core/cookies.py).  A saved login lifts a
  「需要人工验证」 hold of the platform (core/login_guard.py).
* ``verify=True`` is the 「处理验证」 window: it opens the failed task's link (read-only address bar, the same
  profile), watches the page with the existing tests (抖音's captcha elements, 小红书's captcha / login redirects)
  and enables 「验证完成，继续下载」 once the verification is gone and the page is still logged in.
* 登录管理 shows the account, a one-step 「重新登录」 and 「检查登录」 (core/cookies.check_login, optionally a dry run
  of a profile's first posts) with the last result.

v0.13: right before a login is written (the window's 「保存登录状态」, a picked cookies.txt, 「使用 Firefox 的登录
状态」) the main window's 小号 gate is called (``before_first_login``; a first 抖音 / 小红书 login pauses that
platform's queued profile tasks before any could start with it), and after 设置 wrote the cookie choice itself it
looks at once (``after_login_change``).  In the lite build 「重新设置 Cookie」 is usable for a cookies.txt / browser
login.

v0.16 (G4): 「退出登录」 asks first (「取消」 is the default); closing the login window while the page holds a login
that was not saved asks 「保存并关闭 / 不保存」; a saved in-app login switches the platform's cookie choice back to 自动
(and says so), and the main window is told (``_login_saved``: 「重试 N 个等待登录的任务」).  The status column says what
a task really sends (``Settings.cookie_spec``).  登录管理 lists 「我使用的平台」 (「显示全部平台（N）」) and no button
is pressed by Enter.
"""
from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QEventLoop, QObject, QTimer, QUrl, Qt, SIGNAL
from PySide6.QtWidgets import (QDialog, QFileDialog, QFrame, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
                               QMessageBox, QPushButton, QScrollArea, QTableWidget, QTableWidgetItem,
                               QVBoxLayout, QWidget)

from ..core import cookies as CK
from ..core import login_guard
from ..core.models import PLATFORM_LABELS, Platform
from ..core.settings import LOGIN_PLATFORMS, Settings, app_dir, atomic_write_text, login_cookie_file
from . import icons
from .guards import confirm, settle_default
from .platform_rows import ShowAllButton, scope_of
from .theme import set_tier

LOGIN_URLS = {
    "instagram": "https://www.instagram.com/accounts/login/",
    "x": "https://x.com/i/flow/login",
    "threads": "https://www.threads.com/login",
    "weibo": "https://passport.weibo.com/sso/signin?entry=miniblog&source=miniblog&url=https%3A%2F%2Fweibo.com%2F",
    "bilibili": "https://passport.bilibili.com/login",
    "douyin": "https://www.douyin.com/",
    "tiktok": "https://www.tiktok.com/login",
    "xiaohongshu": "https://www.xiaohongshu.com/explore",      # not logged in: the site shows its login page
    # v0.48 netdisk platforms (P3)
    "quark": "https://pan.quark.cn/?fr=pc&platform=pc",
    "uc": "https://drive.uc.cn/",
    "baidu": "https://passport.baidu.com/v2/?login&tpl=mn&u=https%3A%2F%2Fpan.baidu.com%2F",
    "pan123": "https://www.123pan.com/login",
    "aliyun": "https://www.alipan.com/",
}

COOKIE_DOMAINS = {
    "instagram": ("instagram.com",),
    "x": ("x.com", "twitter.com"),
    "threads": ("threads.com", "threads.net", "instagram.com"),
    "weibo": ("weibo.com", "weibo.cn", "sina.com.cn"),
    "bilibili": ("bilibili.com",),
    "douyin": ("douyin.com",),
    "tiktok": ("tiktok.com",),
    # outside mainland China the site sends the browser to rednote.com, where the login then lives
    "xiaohongshu": ("xiaohongshu.com", "rednote.com"),
    # v0.48 netdisk platforms (P3)
    "quark": ("quark.cn",),
    "uc": ("uc.cn",),
    "baidu": ("baidu.com",),
    "pan123": ("123pan.com", "123pan.cn", "123684.com", "123865.com", "123912.com"),
    "aliyun": ("alipan.com", "aliyundrive.com"),
}

# Extra hint above the page for platforms whose login is easy to get wrong.
LOGIN_TIPS = {
    "douyin": "抖音：点页面右上角「登录」，用抖音 App 扫码；看到自己的头像后再点“保存登录状态”。",
    "xiaohongshu": "小红书：用小红书 App 扫码登录，页面不再弹出登录框、显示为已登录后再点“保存登录状态”"
                   "（在海外网络下页面会自动跳到 rednote.com，属正常）。",
}

# Cookies that indicate a logged-in session (used only to show status).
SESSION_KEYS = {
    "instagram": "sessionid", "x": "auth_token", "threads": "sessionid", "weibo": "SUB",
    "bilibili": "SESSDATA", "douyin": "sessionid", "tiktok": "sessionid", "xiaohongshu": "web_session",
    # v0.48 netdisk cookie logins (pan123/aliyun use a Bearer token in login_meta, not a session cookie)
    "quark": "__pus", "uc": "__pus", "baidu": "BDUSS", "pan123": "", "aliyun": "",
}

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")

# v0.16 (G4)
LOGOUT_TITLE = "退出登录"
LOGOUT_TEXT = "移除 {label} 在本程序保存的登录？任务之后按设置中的登录来源下载；cookies.txt 或外部浏览器仍可能提供登录。"
LOGOUT_ACCOUNT = "（账号：{account}）"
LOGOUT_TASKS = "\n{n} 个排队或下载中的 {label} 任务正使用登录来源；已开始的下载不会因此立即切换身份，之后开始或重试时重新读取设置。"
UNSAVED_TITLE = "还没有保存登录"
UNSAVED_TEXT = "你已经在页面里登录，但还没有保存。保存登录状态吗？"
UNSAVED_SAVE, UNSAVED_DISCARD, UNSAVED_CANCEL = "保存并关闭", "不保存", "取消"
MODE_BACK_TO_AUTO = "已改为使用程序内登录；原来的「{was}」不再使用。"
MODE_NAMES = {"none": "不使用", "file": "cookies.txt 文件", "browser": "从浏览器读取"}

PROFILES_DIR = "webprofiles"            # v0.11: <app_dir>/webprofiles/<platform>, one browser profile each
LEGACY_PROFILE_DIR = "webprofile"       # v0.10: one profile for every platform (no longer used)
PROBED = ("xiaohongshu", "bilibili", "douyin")      # platforms whose window reads the logged-in account
FETCHED = ("bilibili", "douyin")        # ... by asking an account endpoint from inside the page
# visitors get the session cookie too: without the page's answer it proves nothing (never replaces a saved login)
GUEST_SESSION = ("xiaohongshu",)
PROBE_MS = 1500                         # account probe interval of the window (page state only, no request)

_profiles: dict = {}                    # platform -> QWebEngineProfile (kept for the process lifetime)
_webengine: Optional[bool] = None

# 小红书: the page's own user/me answers (installed at document creation, like engines/xhs_browser.py)
_JS_XHS_ME_HOOK = r"""
(function(){
  if (window.__ogMeHooked) return;
  window.__ogMeHooked = true;
  var PAT = /\/api\/sns\/web\/v2\/user\/me(\?|$)/;
  function take(text) {
    try {
      var d = JSON.parse(text);
      if (d && d.data && typeof d.data.guest === 'boolean')
        window.__ogMe = {guest: d.data.guest, nickname: String(d.data.nickname || '')};
      else if (d && (d.code === -100 || d.code === -101 || d.code === -104))
        window.__ogMe = {guest: true, nickname: ''};
    } catch (e) {}
  }
  var of = window.fetch;
  if (of) {
    window.fetch = function(input) {
      var url = (typeof input === 'string') ? input : (input && input.url) || '';
      var p = of.apply(this, arguments);
      try {
        if (PAT.test(String(url))) p.then(function(r){ try { r.clone().text().then(take); } catch (e) {} },
                                          function(){});
      } catch (e) {}
      return p;
    };
  }
  var oo = XMLHttpRequest.prototype.open, os_ = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function(m, url) { this.__ogUrl = url; return oo.apply(this, arguments); };
  XMLHttpRequest.prototype.send = function() {
    var x = this;
    try {
      if (PAT.test(String(x.__ogUrl))) x.addEventListener('loadend', function(){ try { take(x.responseText); }
                                                                           catch (e) {} });
    } catch (e) {}
    return os_.apply(this, arguments);
  };
})();
"""

_JS_PROBE = r"""
(function(){
  var out = {state: '', nick: '', href: String(location.href), title: String(document.title || ''),
             captcha: false, fetched: false};
  function unref(x){ try { if (x && typeof x === 'object' && x.__v_isRef) return ('_value' in x) ? x._value : x.value; }
                     catch (e) {} return x; }
  try { __BODY__ } catch (e) {}
  return JSON.stringify(out);
})()
"""

_PROBE_BODY = {
    "xiaohongshu": r"""
      var st = window.__INITIAL_STATE__, u = st ? unref(st.user) : null;
      if (u && typeof u === 'object') {
        var li = unref(u.loggedIn), info = unref(u.userInfo);
        if (li === true) { out.state = 'logged_in'; out.nick = String((info && unref(info.nickname)) || ''); }
        else if (li === false) { out.state = 'guest'; }
      }
      var me = window.__ogMe;
      if (me && typeof me.guest === 'boolean') {
        out.state = me.guest ? 'guest' : 'logged_in';
        if (me.nickname) out.nick = me.nickname;
      }
      out.captcha = /\/website-login\/captcha/.test(location.pathname) || /安全验证|验证码/.test(document.title || '');
    """,
    "bilibili": r"""
      var n = window.__ogNav;
      if (n) {
        out.fetched = true;
        if (n.isLogin) { out.state = 'logged_in'; out.nick = n.uname || ''; }
        else if (n.ok) { out.state = 'guest'; }
      }
      if (__FETCH__ && !window.__ogNavBusy) {
        window.__ogNavBusy = true;
        fetch('https://api.bilibili.com/x/web-interface/nav', {credentials: 'include'})
          .then(function(r){ return r.json(); })
          .then(function(d){ var dd = (d && d.data) || {};
                             window.__ogNav = {ok: true, isLogin: !!dd.isLogin, uname: String(dd.uname || '')}; })
          .catch(function(){ window.__ogNav = {ok: false, isLogin: false, uname: ''}; })
          .then(function(){ window.__ogNavBusy = false; });
      }
    """,
    "douyin": r"""
      try {
        var el = document.getElementById('RENDER_DATA');
        if (el) {
          var d = JSON.parse(decodeURIComponent(el.textContent || ''));
          var u = d && d.app && d.app.user;
          if (u && u.isLogin === true) {
            out.state = 'logged_in'; out.nick = String((u.info && u.info.nickname) || '');
          }
          else if (u && u.isLogin === false) { out.state = 'guest'; }
        }
      } catch (e) {}
      var a = window.__ogAcct;
      if (a) { out.fetched = true; if (a.nick) { out.state = 'logged_in'; out.nick = a.nick; } }
      if (__FETCH__ && !window.__ogAcctBusy && /(^|\.)douyin\.com$/.test(location.hostname)) {
        window.__ogAcctBusy = true;
        fetch('/passport/web/account/info/?aid=6383&account_sdk_source=web', {credentials: 'include'})
          .then(function(r){ return r.json(); })
          .then(function(d){ var dd = (d && d.data) || {};
                             window.__ogAcct = {nick: String(dd.screen_name || dd.name || '')}; })
          .catch(function(){ window.__ogAcct = {nick: ''}; })
          .then(function(){ window.__ogAcctBusy = false; });
      }
      out.captcha = (function(){
        if (/验证码|验证/.test(document.title || '')) return true;
        var els = document.querySelectorAll('#captcha_container, .captcha_verify_container, iframe[src*="captcha"], '
          + 'iframe[src*="verify"], [class*="captcha"], [id*="captcha"], [class*="verify-"]');
        for (var i = 0; i < els.length; i++) {
          var e = els[i], r = e.getBoundingClientRect(), cs = getComputedStyle(e);
          if (r.width > 100 && r.height > 100 && cs.visibility !== 'hidden' && cs.display !== 'none') return true;
        }
        return false;
      })();
    """,
    "pan123": r"""
      try {
        var host = (location.hostname || '').toLowerCase();
        if (/(^|\.)(123pan\.com|123pan\.cn|123684\.com|123865\.com|123912\.com)$/.test(host)
            || host === '127.0.0.1' || host === 'localhost') {
          var t = localStorage.getItem('authorToken') || '';
          if (t) { out.state = 'logged_in'; out.token = t; }
        }
      } catch (e) {}
    """,
    "aliyun": r"""
      try {
        var host = (location.hostname || '').toLowerCase();
        if (/(^|\.)(aliyundrive\.com|alipan\.com)$/.test(host)
            || host === '127.0.0.1' || host === 'localhost') {
          var t = localStorage.getItem('token') || '';
          if (t) { out.state = 'logged_in'; out.token = t; }
        }
      } catch (e) {}
    """,
}
_JS_FORGET_ACCOUNT = "window.__ogNav = null; window.__ogAcct = null; window.__ogNavBusy = false; " \
                     "window.__ogAcctBusy = false; 1"


def probe_js(platform: str, fetch: bool = False) -> str:
    """The account probe of the window for ``platform`` (a JSON string: state / nick / href / title / captcha /
    fetched); ``fetch`` lets B站 / 抖音 ask their account endpoint once more."""
    body = _PROBE_BODY.get(platform, "").replace("__FETCH__", "true" if fetch else "false")
    return _JS_PROBE.replace("__BODY__", body)


def webengine_available() -> bool:
    """True when PySide6.QtWebEngine* can be imported (False in the lite build)."""
    global _webengine
    if _webengine is None:
        try:
            import PySide6.QtWebEngineCore  # noqa: F401
            import PySide6.QtWebEngineWidgets  # noqa: F401
            _webengine = True
        except Exception:  # noqa: BLE001 - ImportError, or a DLL that fails to load
            _webengine = False
    return _webengine


# ====================================================================== per-platform browser profiles
def profile_dir(platform: str) -> Path:
    return app_dir() / PROFILES_DIR / platform


def _read_export(path: Path) -> list[tuple[str, str, bool, float, str, str]]:
    """(domain, path, secure, expiry, name, value) of the login helper's own export (values stay in memory)."""
    out = []
    try:
        text = Path(path).read_text("utf-8-sig", errors="replace")
    except OSError:
        return out
    for raw in text.splitlines():
        line = raw[len("#HttpOnly_"):] if raw.startswith("#HttpOnly_") else raw
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        f = line.split("\t")
        if len(f) < 7 or not f[0].strip() or not f[5].strip():
            continue
        out.append((f[0].strip(), f[2] or "/", f[3].strip().upper() == "TRUE", CK.normalize_expiry(f[4]),
                    f[5].strip(), f[6]))
    return out


def _seed_from_export(prof, platform: str) -> int:
    """A new profile starts from the platform's exported cookies (the v0.10 shared profile is not carried over),
    so a saved login still shows in the window.  Returns the number of cookies set."""
    f = login_cookie_file(platform)
    rows = _read_export(f) if f.exists() else []
    if not rows:
        return 0
    from PySide6.QtCore import QByteArray, QDateTime
    from PySide6.QtNetwork import QNetworkCookie

    store = prof.cookieStore()
    n = 0
    for dom, cpath, secure, exp, name, value in rows:
        try:
            qc = QNetworkCookie(QByteArray(name.encode("utf-8")), QByteArray(value.encode("utf-8")))
            qc.setDomain(dom)
            qc.setPath(cpath or "/")
            qc.setSecure(secure)
            if exp > 0:
                qc.setExpirationDate(QDateTime.fromSecsSinceEpoch(int(exp)))
            store.setCookie(qc, QUrl(("https://" if secure else "http://") + dom.lstrip(".") + "/"))
            n += 1
        except Exception:  # noqa: BLE001 - one odd line must not stop the others
            continue
    return n


def _web_profile(platform: str, seed: bool = True):
    """The persistent browser profile of ``platform`` (created once per process)."""
    prof = _profiles.get(platform)
    if prof is None:
        from PySide6.QtWebEngineCore import QWebEngineProfile, QWebEngineScript

        store = profile_dir(platform)
        fresh = not store.exists()
        prof = QWebEngineProfile(f"COZONE-{platform}")
        prof.setPersistentStoragePath(str(store))
        prof.setCachePath(str(store / "cache"))
        prof.setPersistentCookiesPolicy(QWebEngineProfile.ForcePersistentCookies)
        prof.setHttpUserAgent(UA)
        if platform == "xiaohongshu":
            sc = QWebEngineScript()
            sc.setName("og_login_me")
            sc.setSourceCode(_JS_XHS_ME_HOOK)
            sc.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentCreation)
            sc.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
            sc.setRunsOnSubFrames(False)
            prof.scripts().insert(sc)
        _profiles[platform] = prof
        if fresh and seed:
            _seed_from_export(prof, platform)
    return prof


def _clear_profile(platform: str, remove_files: bool = True) -> None:
    """Forget the embedded browser's session of ``platform`` only (cookies, cache, visited links; with
    ``remove_files`` also its storage directory and the old shared v0.10 one).  Every step is best-effort:
    files a live profile holds open are skipped, its cookie store was already emptied."""
    prof = _profiles.get(platform)
    if prof is not None:
        for fn in (lambda: prof.cookieStore().deleteAllCookies(), prof.clearHttpCache, prof.clearAllVisitedLinks):
            try:
                fn()
            except Exception:  # noqa: BLE001
                pass
    if remove_files:
        for d in (profile_dir(platform), app_dir() / LEGACY_PROFILE_DIR):
            try:
                if d.is_dir():
                    shutil.rmtree(d, ignore_errors=True)
            except Exception:  # noqa: BLE001
                pass


def _clear_web_profile(platform: Optional[str] = None) -> None:
    """v0.10 name: forget one platform's browser session, or every platform's (``None``)."""
    for p in ([platform] if platform else list(LOGIN_PLATFORMS)):
        _clear_profile(p)


def reset_web_profile(platform: str) -> None:
    """「重新登录」: the window opens on an empty session (the export stays until a new login is saved)."""
    if webengine_available():
        _web_profile(platform, seed=False)
        _clear_profile(platform, remove_files=False)


def _find_settings(widget, settings: Optional[Settings] = None) -> Settings:
    """The live Settings object: passed in, or found on an ancestor window (MainWindow.s)."""
    if settings is not None:
        return settings
    w = widget
    while w is not None:
        s = getattr(w, "s", None)
        if isinstance(s, Settings):
            return s
        w = w.parent() if hasattr(w, "parent") else None
    return Settings.load()


def _window_hook(widget, name: str):
    """The callable attribute ``name`` of ``widget`` or of an ancestor window (the main window), as in
    ``_find_settings``."""
    w = widget
    while w is not None:
        fn = getattr(w, name, None)
        if callable(fn):
            return fn
        w = w.parent() if hasattr(w, "parent") else None
    return None


def before_first_login(widget, platform: str, how: str = "export"):
    """v0.13: the main window's 小号 gate (``mw_subscriptions._first_login_gate``): called right before a login of
    ``platform`` is written (``how``: "export" = the login window's cookies/<platform>.txt, "file" = a picked
    cookies.txt, "browser" = the browser's cookies, "auto" = 设置 switching to 自动 with a login export there), so a
    first 抖音 / 小红书 login pauses the queued tasks before any of them could start with it.  Returns the gate's undo
    (call it when the write failed) or None; never raises."""
    gate = _window_hook(widget, "_first_login_gate")
    if gate is None:
        return None
    try:
        return gate(platform, how)
    except Exception:  # noqa: BLE001 - the login is saved all the same
        return None


def after_login_change(widget, platforms) -> None:
    """v0.13: a dialog that wrote the cookie choice itself (设置) changed the logins of ``platforms``: the main window's
    gate looks at once (``mw_subscriptions._gate_check``), not only when 登录管理 closes; never raises."""
    check = _window_hook(widget, "_gate_check")
    if check is not None and platforms:
        try:
            check(list(platforms))
        except Exception:  # noqa: BLE001
            pass


def login_saved(widget, platform: str) -> None:
    """v0.16: tell the main window that a login of ``platform`` was saved (``_login_saved``); never raises."""
    hook = _window_hook(widget, "_login_saved")
    if hook is not None:
        try:
            hook(platform)
        except Exception:  # noqa: BLE001 - the login is saved all the same
            pass


def use_saved_login(widget, platform: str) -> str:
    """v0.16: a login saved in the login window is the one tasks send: a cookie choice other than 自动 goes back to
    自动 (the user's own cookies.txt is kept, only no longer used).  Returns the sentence that says so ('' when it was
    自动 already, or the choice could not be saved)."""
    try:
        s = _find_settings(widget)
        c = dict(s.cookies.get(platform) or {}) if isinstance(s.cookies, dict) else {}
        was = str(c.get("mode") or "auto")
        if was == "auto":
            return ""
        c["mode"] = "auto"
        s.cookies[platform] = c
        s.save()
    except Exception:  # noqa: BLE001 - the login itself is saved
        return ""
    return "\n" + MODE_BACK_TO_AUTO.format(was=MODE_NAMES.get(was, was))


def confirm_logout(widget, platform: str) -> bool:
    """「退出登录」 asks first (「取消」 is the default and the Esc button): which account goes and how many waiting
    tasks of the platform carry the login now.  True: log out."""
    label = PLATFORM_LABELS[Platform(platform)]
    text = LOGOUT_TEXT.format(label=label)
    try:
        account = CK.account_text(platform) if is_logged_in(platform) else ""
    except Exception:  # noqa: BLE001
        account = ""
    if account:
        text += LOGOUT_ACCOUNT.format(account=account)
    w = widget
    while w is not None and getattr(w, "sched", None) is None:
        w = w.parent() if hasattr(w, "parent") else None
    try:
        from ..core.scheduler import QUEUED, RUNNING

        n = sum(1 for t in list(w.sched.tasks.values()) if t.spec.platform == platform
                and t.status in (QUEUED, RUNNING) and t.spec.cookies) if w is not None else 0
    except Exception:  # noqa: BLE001 - the question goes without the count
        n = 0
    if n:
        text += LOGOUT_TASKS.format(n=n, label=label)
    return confirm(widget, LOGOUT_TITLE, text, ok_text=LOGOUT_TITLE, danger=True)


def _lite_login(platform: str, settings: Settings) -> bool:
    """The lite build's login of ``platform``: a picked cookies.txt or the browser's cookies (no login export)."""
    try:
        c = settings.cookie_choice(platform)
    except Exception:  # noqa: BLE001
        return False
    return (c.mode == "file" and bool(c.file)) or (c.mode == "browser" and bool(c.browser))


def is_logged_in(platform: str) -> bool:
    if platform in CK.TOKEN_LOGIN:
        return CK.has_token_login(platform)
    f = login_cookie_file(platform)
    if not f.exists():
        return False
    key = SESSION_KEYS.get(platform, "")
    if not key:
        return False
    try:
        for raw in f.read_text("utf-8-sig", errors="replace").splitlines():
            line = raw[len("#HttpOnly_"):] if raw.startswith("#HttpOnly_") else raw
            if line and not line.lstrip().startswith("#") and line.count("\t") >= 6:
                parts = line.split("\t")
                if parts[5].strip() == key and parts[6].strip():
                    return True
        return False
    except Exception:
        return False


def logout(platform: str, settings: Optional[Settings] = None, *, keep_choice: bool = False) -> None:
    """退出登录 for ``platform``: delete the login helper's export and its meta, forget this platform's embedded
    browser session (:func:`_clear_profile`; other platforms keep theirs) and, when the user had pointed the
    platform at their own cookies.txt, switch the mode back to "auto" -- their file itself is never deleted.
    A verification hold is lifted only if no effective login source remains. 登录管理 preserves an explicit
    file/browser choice; Cookie 状态 passes settings and changes its explicit file choice back to auto."""
    try:
        login_cookie_file(platform).unlink(missing_ok=True)
    except OSError:
        pass
    CK.clear_login_meta(platform)
    _clear_profile(platform)
    if settings is not None and not keep_choice:
        c = dict(settings.cookies.get(platform, {}))
        if c.get("mode") == "file":
            c["mode"] = "auto"
            settings.cookies[platform] = c
            try:
                settings.save()
            except OSError:
                c["mode"] = "file"       # A failed save did not remove the persistent source.
                settings.cookies[platform] = c
    try:
        effective = settings if settings is not None else Settings.load()
        if not effective.cookie_spec(platform) and not CK.has_token_login(platform):
            login_guard.release(platform)
    except Exception:  # noqa: BLE001 - unknown source / failed probe must keep the protective hold
        pass


def cookie_status(platform: str, settings: Settings) -> str:
    """Human-readable login state for the manager table.  v0.16: what a task of the platform really sends
    (``Settings.cookie_spec``) - an in-app login the cookie choice does not use is said to be unused."""
    c = settings.cookie_choice(platform)
    logged = is_logged_in(platform)
    if c.mode == "none":
        return "不使用登录状态" + ("（已保存的登录没有用上）" if logged else "")
    if c.mode == "file":
        if c.file and os.path.exists(c.file):
            return "📄 使用 cookies.txt"
        return "📄 cookies.txt 找不到 · 当前不登录下载"
    if c.mode == "browser" and c.browser:
        return f"🌐 从 {c.browser} 读取"
    if logged:
        try:     # the saved login's own expiry (core/cookies.py): an expired login is not shown as fine
            st = CK.cookie_status(platform, settings)
            if st.source == "login" and st.state == "expired":
                return "⚠️ 登录已过期"
            if st.source == "login" and st.state == "soon":
                return "✅ 已登录（7 天内过期）"
        except Exception:  # noqa: BLE001 - a status text must never break the dialog
            pass
        return "✅ 已登录"
    return "未登录"


def LoginBrowser(platform: str, parent=None, settings: Optional[Settings] = None,  # noqa: N802
                 url: Optional[str] = None, verify: bool = False) -> QDialog:
    """Dialog that gets a login state for ``platform``.

    Full build: embedded browser (``WebLoginBrowser``; ``url`` / ``verify`` for 「处理验证」). Lite build: a
    dialog explaining how to supply cookies.txt (``ManualLoginDialog``). Both are used as
    ``LoginBrowser(platform, parent).exec()`` → truthy when a login state was saved.
    """
    if webengine_available():
        return WebLoginBrowser(platform, parent, url=url, verify=verify)
    return ManualLoginDialog(platform, parent, settings)


def _host(url: str) -> str:
    try:
        return (QUrl(url).host() or "").lower()
    except Exception:  # noqa: BLE001
        return ""


class WebLoginBrowser(QDialog):
    """The platform's page in an embedded browser on its own profile.  ``verify``: the 「处理验证」 window (see the
    module docstring).  ``cookie_domains`` replaces COOKIE_DOMAINS[platform] (tests point it at a local site)."""

    def __init__(self, platform: str, parent=None, url: Optional[str] = None, verify: bool = False,
                 cookie_domains: Optional[tuple] = None):
        super().__init__(parent)
        from PySide6.QtWebEngineCore import QWebEnginePage
        from PySide6.QtWebEngineWidgets import QWebEngineView

        self.platform = platform
        self.verify = bool(verify)
        self.domains = tuple(cookie_domains or COOKIE_DOMAINS[platform])
        self.label = PLATFORM_LABELS[Platform(platform)]
        if self.verify:
            self.setWindowTitle(f"处理验证 — {self.label}：在页面里完成验证，看到正常页面后点“验证完成，继续下载”")
        else:
            self.setWindowTitle(f"登录 {self.label} — 登录完成后点击“保存登录状态”")
        self.resize(1100, 820)
        self.cookies: dict[tuple, object] = {}
        self.account: dict = {}          # last probe answer (see probe_js)
        self.result = ""                 # what _save did: saved | guest | error
        self.nickname = ""
        self.loaded = False
        self._closed = False
        self._probing = 0.0              # monotonic start of a probe in flight (0 = none)
        self._last_fetch = 0.0
        self._baidu_redirected = False

        self.profile = prof = _web_profile(platform)
        store = prof.cookieStore()
        store.cookieAdded.connect(self._added)
        store.cookieRemoved.connect(self._removed)
        store.loadAllCookies()

        start = url or LOGIN_URLS[platform]

        class _LoginSitePage(QWebEnginePage):
            def javaScriptConsoleMessage(self, _level, _message, _line, _source):  # noqa: N802
                # WebEngine's default handler forwards page messages and URLs into the app log.
                pass

        self.view = QWebEngineView(self)
        self.page = _LoginSitePage(prof, self.view)
        self.view.setPage(self.page)
        self.view.urlChanged.connect(self._url_changed)
        self.view.loadFinished.connect(self._load_finished)

        self.address = QLineEdit(start)
        self.address.setReadOnly(True)                     # the window shows where it is; it is no browser
        self.address.setToolTip("当前页面地址（只读）")
        self.account_label = QLabel("正在检测登录状态…")
        self.account_label.setWordWrap(True)
        if self.verify:
            tip = QLabel(f"{self.label} 要求人工验证。请在下方页面里完成滑块 / 验证码（如果页面要求登录，就在页面里"
                         "重新登录）。验证通过、页面正常显示后点「验证完成，继续下载」，暂停的任务会自动继续。")
        else:
            tip = QLabel("在下方页面正常登录（账号密码 / 扫码均可）。登录信息只保存在本机，用于下载需要登录的内容。"
                         "建议使用小号，避免主账号被风控。"
                         + (("\n" + LOGIN_TIPS[platform]) if platform in LOGIN_TIPS else ""))
        tip.setWordWrap(True)
        self.save_btn = QPushButton("验证完成，继续下载" if self.verify else "保存登录状态")
        self.save_btn.setDefault(True)
        self.save_btn.clicked.connect(self._save)
        if self.verify:
            self.save_btn.setEnabled(False)
        cancel = QPushButton("关闭")
        cancel.clicked.connect(self.reject)
        settle_default(self, self.save_btn)
        from .studio.widgets import polish_studio_dialog, style_dialog_buttons
        style_dialog_buttons(primary=(self.save_btn,), ghost=(cancel,))
        bar = QHBoxLayout()
        bar.addWidget(tip, 1)
        bar.addWidget(self.save_btn)
        bar.addWidget(cancel)
        lay = QVBoxLayout(self)
        self.setObjectName("ogStudioModal")
        polish_studio_dialog(
            self,
            lay,
            f"处理验证 · {self.label}" if self.verify else f"登录 {self.label}",
            "在内置安全浏览器中完成登录或人机验证，Cookie 仅保存在本机",
            margins=(16, 14, 16, 14),
            spacing=8,
            animate=False,
        )
        lay.addLayout(bar)
        lay.addWidget(self.account_label)
        lay.addWidget(self.address)
        lay.addWidget(self.view, 1)

        self._timer = QTimer(self, interval=PROBE_MS, timeout=self._probe)
        self._timer.start()
        self.view.load(QUrl(start))

    # ------------------------------------------------------------------ cookies
    def _key(self, c):
        return (c.domain(), c.path(), c.name().data())

    def _added(self, c):
        self.cookies[self._key(c)] = c

    def _removed(self, c):
        self.cookies.pop(self._key(c), None)

    def _mine(self, c) -> bool:
        return CK.domain_matches(c.domain(), self.domains)

    def _has_cookie(self, name: str) -> bool:
        if not name:
            return False
        return any(c.name().data().decode("utf-8", "replace") == name and bool(c.value().data()) and self._mine(c)
                   for c in list(self.cookies.values()))

    def _parsed_token_fields(self) -> dict:
        raw = str((self.account or {}).get("token") or "").strip()
        if not raw:
            return {}
        if self.platform == "pan123":
            tok = CK.parse_pan123_token(raw)
            return {"authorToken": tok} if tok else {}
        if self.platform == "aliyun":
            parsed = CK.parse_aliyun_token(raw)
            if parsed.get("refresh_token"):
                out = {"access_token": parsed.get("access_token", ""),
                       "refresh_token": parsed["refresh_token"]}
                if parsed.get("nickname"):
                    out["nickname"] = parsed["nickname"]
                return out
        return {}

    def _maybe_redirect_baidu(self) -> bool:
        """When Baidu login sets BDUSS on passport.baidu.com without STOKEN, navigate once to
        pan.baidu.com/disk/main so Baidu issues STOKEN."""
        if (self.platform != "baidu" or self.verify or self._baidu_redirected
                or not self._has_cookie("BDUSS") or self._has_cookie("STOKEN")):
            return False
        cur = str((self.account or {}).get("href") or (self.address.text() if hasattr(self, "address") else ""))
        host = _host(cur)
        if host and host != "pan.baidu.com":
            self._baidu_redirected = True
            view = getattr(self, "view", None)
            if view is not None:
                try:
                    view.load(QUrl("https://pan.baidu.com/disk/main"))
                except Exception:  # noqa: BLE001
                    pass
            return True
        return False

    def has_session(self) -> bool:
        """The platform's login cookie (SESSION_KEYS) is in the profile, or a token login captured a valid token."""
        if self.platform in CK.TOKEN_LOGIN:
            return bool(self._parsed_token_fields())
        if self.platform == "baidu":
            return self._has_cookie("BDUSS") and self._has_cookie("STOKEN")
        key = SESSION_KEYS.get(self.platform, "")
        return self._has_cookie(key)

    def unsaved_session(self) -> bool:
        """v0.16: the page holds a login whose session cookie/token is not the one saved - never a
        visitor's (the page says 游客, or a site that gives visitors the cookie too did not say who is logged in)."""
        if self.platform in CK.TOKEN_LOGIN:
            parsed = self._parsed_token_fields()
            if not parsed:
                return False
            saved = CK.read_login_meta(self.platform) or {}
            if self.platform == "pan123":
                return parsed.get("authorToken") != str(saved.get("authorToken") or "")
            if self.platform == "aliyun":
                return (parsed.get("refresh_token") != str(saved.get("refresh_token") or "")
                        or (bool(parsed.get("access_token"))
                            and parsed.get("access_token") != str(saved.get("access_token") or "")))
            return False
        if self.platform == "baidu" and not self.has_session():
            return False
        key = SESSION_KEYS.get(self.platform, "")
        if not key:
            return False
        now = {c.value().data().decode("utf-8", "replace") for c in list(self.cookies.values())
               if c.name().data().decode("utf-8", "replace") == key and bool(c.value().data()) and self._mine(c)}
        if not now:
            return False
        try:
            state, _nick = self.decide()
        except Exception:  # noqa: BLE001 - no page state: the cookie alone tells
            state = "unknown"
        if state == "guest" or (state == "unknown" and self.platform in GUEST_SESSION):
            return False
        saved = set()
        try:
            for raw in login_cookie_file(self.platform).read_text("utf-8-sig", errors="replace").splitlines():
                line = raw[len("#HttpOnly_"):] if raw.startswith("#HttpOnly_") else raw
                parts = line.split("\t")
                if len(parts) >= 7 and parts[5] == key:
                    saved.add(parts[6])
        except OSError:
            pass
        return not (now & saved)

    def export_text(self) -> tuple[str, int]:
        """(the Netscape file, number of cookies) of this platform's cookies -- the same lines as before v0.11."""
        lines = ["# Netscape HTTP Cookie File", "# Saved by COZONE login helper", ""]
        n = 0
        for c in list(self.cookies.values()):
            if not self._mine(c):
                continue
            dom = c.domain()
            name = c.name().data().decode("utf-8", "replace")
            value = c.value().data().decode("utf-8", "replace")
            exp = 0 if c.isSessionCookie() else int(c.expirationDate().toSecsSinceEpoch())
            sub = "TRUE" if dom.startswith(".") else "FALSE"
            lines.append("\t".join([dom, sub, c.path() or "/", "TRUE" if c.isSecure() else "FALSE",
                                    str(max(exp, 0)), name, value]))
            n += 1
        return "\n".join(lines) + "\n", n

    # ------------------------------------------------------------------ page
    def _url_changed(self, url) -> None:
        try:
            self.address.setText(url.toString())
        except RuntimeError:
            pass

    def _load_finished(self, ok: bool) -> None:
        self.loaded = bool(ok)
        self._probe()

    def _wait(self, ms: int) -> None:
        loop = QEventLoop()
        QTimer.singleShot(int(ms), loop.quit)
        loop.exec()

    def _eval(self, js: str, timeout: float = 3.0):
        """Run ``js`` in the page and wait for its result (None on timeout)."""
        res: dict = {}
        loop = QEventLoop()

        def cb(v):
            res["v"] = v
            loop.quit()

        self.page.runJavaScript(js, 0, cb)
        QTimer.singleShot(int(timeout * 1000), loop.quit)
        loop.exec()
        return res.get("v")

    def _want_fetch(self, force: bool) -> bool:
        """B站 / 抖音 ask their account endpoint once when the login cookie appears and once more on save --
        never on every probe (low traffic on the account)."""
        if self.platform not in FETCHED or not self.has_session():
            return False
        return force or not self._last_fetch

    def _probe(self, force: bool = False) -> None:
        if self._closed or (self._probing and time.monotonic() - self._probing < 5.0):
            return
        fetch = self._want_fetch(force)
        if fetch:
            self._last_fetch = time.monotonic()
        self._probing = time.monotonic()
        try:
            self.page.runJavaScript(probe_js(self.platform, fetch), 0, self._on_probe)
        except RuntimeError:
            self._probing = 0.0

    def _on_probe(self, raw) -> None:
        self._probing = 0.0
        if self._closed:
            return
        try:
            d = json.loads(raw) if raw else {}
        except (TypeError, ValueError):
            d = {}
        if isinstance(d, dict) and d:
            self.account = d
        try:
            self._show_state()
        except RuntimeError:            # the dialog is being deleted
            pass

    def decide(self) -> tuple[str, str]:
        """("logged_in" | "guest" | "unknown", nickname) from the session cookie and the page's account answer."""
        a = self.account or {}
        st, nick = str(a.get("state") or ""), str(a.get("nick") or "").strip()
        if not self.has_session():
            return "guest", ""
        if st == "guest" and self.platform in ("xiaohongshu", "bilibili"):
            return "guest", ""         # 小红书 gives visitors a web_session too; B站's nav is the server's answer
        if st == "logged_in":
            return "logged_in", nick
        return "unknown", ""

    def _verify_state(self) -> tuple[bool, str]:
        """「处理验证」: (may continue, text)."""
        a = self.account or {}
        href = str(a.get("href") or self.address.text())
        issue = None
        if self.platform == "xiaohongshu":
            from ..engines import xiaohongshu_parse as X

            issue = X.classify_final_url(href)
        if a.get("captcha") or (issue is not None and issue.kind in ("captcha", "risk")):
            return False, "页面仍要求验证：请先在下方完成验证"
        state, nick = self.decide()
        if (issue is not None and issue.kind == "login") or state == "guest":
            return False, "页面要求登录：请在下方重新登录（扫码），完成后再继续"
        if not self.loaded:
            return False, "页面加载中…"
        return True, "验证已通过，仍是登录状态" + (f"：{nick}" if nick else "") + "，可以点「验证完成，继续下载」"

    def _show_state(self) -> None:
        if self.verify:
            ok, text = self._verify_state()
            self.save_btn.setEnabled(ok)
            self.account_label.setText(text)
            return
        if self.platform == "baidu" and self._has_cookie("BDUSS") and not self._has_cookie("STOKEN"):
            self._maybe_redirect_baidu()
        state, nick = self.decide()
        if state == "guest":
            if self.platform == "baidu" and self._has_cookie("BDUSS") and not self._has_cookie("STOKEN"):
                text = "已检测到 BDUSS，正在进入百度网盘主页获取 STOKEN（缺少 STOKEN 无法下载）…"
            else:
                text = "当前是游客，请先扫码登录" if self.platform in PROBED else "未检测到登录凭证，请先登录"
        elif state == "logged_in":
            text = f"已登录：{nick}" if nick else "已登录"
        elif self.platform in GUEST_SESSION:
            text = "还不能确认是否已登录（游客也有会话 Cookie），请等页面显示已登录"
        elif self.platform in PROBED:
            text = "已检测到登录凭证（未能确认账号）"
        else:
            text = "已检测到登录凭证"
        self.account_label.setText(text)

    def refresh_account(self, timeout: float = 4.0) -> dict:
        """Ask the page once more and wait for the answer (B站 / 抖音: a fresh account request)."""
        if self._closed:
            return self.account
        fetch = self._want_fetch(True)
        if fetch:
            self._eval(_JS_FORGET_ACCOUNT, 2)
            self._last_fetch = time.monotonic()
        deadline = time.monotonic() + timeout
        first = True
        while True:
            raw = self._eval(probe_js(self.platform, fetch and first), 2)
            first = False
            try:
                d = json.loads(raw) if raw else {}
            except (TypeError, ValueError):
                d = {}
            if isinstance(d, dict) and d:
                self.account = d
            if not fetch or self.account.get("fetched") or time.monotonic() >= deadline:
                break
            self._wait(250)
        self._show_state()
        return self.account

    # ------------------------------------------------------------------ save
    def _message(self, kind: str, title: str, text: str) -> None:
        (QMessageBox.warning if kind == "warning" else QMessageBox.information)(self, title, text)

    def _save(self) -> str:
        """Export the platform's cookies -- never a visitor's over an existing login.  Returns saved / guest /
        unknown / error (also in ``self.result``)."""
        if self._closed:
            return ""
        self.refresh_account()
        if self.verify:
            ok, text = self._verify_state()
            if not ok:
                self.result = "guest" if "登录" in text else "verify"
                self._message("warning", "还不能继续", text)
                return self.result
        state, nick = self.decide()
        token_fields = self._parsed_token_fields() if self.platform in CK.TOKEN_LOGIN else {}
        if self.platform in CK.TOKEN_LOGIN and not token_fields:
            self.result = "guest"
            had = " 已保存的登录状态保持不变。" if is_logged_in(self.platform) else ""
            self._message("warning", "还没有登录",
                          f"未能在页面中读取到有效的 {self.label} 登录令牌，没有保存。"
                          "请先完成登录并进入网盘主页后再点「保存登录状态」。" + had)
            return "guest"
        if state == "guest":
            self.result = "guest"
            had = " 已保存的登录状态保持不变。" if is_logged_in(self.platform) else ""
            if self.platform == "baidu" and self._has_cookie("BDUSS") and not self._has_cookie("STOKEN"):
                self._maybe_redirect_baidu()
                self._message("warning", "登录尚未完成（缺少 STOKEN）",
                              "已检测到百度账号 BDUSS，但尚未获取到网盘 STOKEN（缺少 STOKEN 会导致下载失败）。"
                              "请等待页面跳转到百度网盘主页（pan.baidu.com/disk/main）并加载完成后，再点「保存登录状态」。"
                              + had)
                return "guest"
            self._message("warning", "还没有登录",
                          ("当前页面还是游客状态，没有保存。请先扫码登录，看到自己的头像 / 昵称后再点「保存登录状态」。"
                           if self.platform in PROBED else
                           "没有检测到登录凭证，没有保存。请先在页面里登录，再点「保存登录状态」。") + had)
            return "guest"
        if state == "unknown" and not self.verify and self.platform in GUEST_SESSION and is_logged_in(self.platform):
            # the page did not say who is logged in, and a visitor has the session cookie too: keep the saved login
            self.result = "unknown"
            self._message("warning", "未能确认登录",
                          "没能从页面确认当前是否已登录（游客也有会话 Cookie），为免把能用的登录换成游客状态，"
                          "没有覆盖已保存的登录状态。请等页面显示「已登录」后再点「保存登录状态」；"
                          "确定已登录时，可先在「登录管理」里「退出登录」再登录保存。")
            return "unknown"
        text, _n = self.export_text()
        undo = before_first_login(self, self.platform)       # v0.13: a first 小号 login pauses the queue first
        try:
            atomic_write_text(login_cookie_file(self.platform), text)
        except OSError as e:
            if callable(undo):
                undo()
            self.result = "error"
            self._message("warning", "保存失败", f"无法保存登录状态：{e}")
            return "error"
        fields = dict(nickname=nick, confirmed=state == "logged_in",
                      saved_at=time.time(), ua=UA, site=_host(self.address.text()))
        if token_fields:
            parsed_nick = str(token_fields.get("nickname") or "").strip()
            for k, v in token_fields.items():
                if k != "nickname":
                    fields[k] = v
            if parsed_nick and not nick:
                nick = parsed_nick
                fields["nickname"] = nick
        CK.write_login_meta(self.platform, replace=True, **fields)
        try:
            login_guard.release(self.platform)          # a fresh login: the platform's tasks may go on
        except Exception:  # noqa: BLE001
            pass
        self.nickname = nick
        self.result = "saved"
        switched = use_saved_login(self, self.platform)
        if not self.verify:
            if state == "logged_in" or self.platform not in PROBED:
                head = f"已登录：{nick}。" if nick else ""
                self._message("info", "已保存", head + "登录状态已保存，之后下载会自动使用。" + switched)
            else:
                self._message("info", "已保存（未确认账号）",
                              "已保存登录状态，但没能从页面读到账号信息。下载前可在「登录管理」里点「检查登录」核对。"
                              + switched)
        self.accept()
        login_saved(self, self.platform)
        return "saved"

    def _ask_unsaved(self) -> str:
        """「保存并关闭 / 不保存 / 取消」 when the window closes with a login that was not saved: 'save' / 'discard' /
        'cancel' (tests replace this method)."""
        box = QMessageBox(self)
        box.setWindowTitle(UNSAVED_TITLE)
        box.setText(UNSAVED_TEXT)
        box.setIcon(QMessageBox.Question)
        save = box.addButton(UNSAVED_SAVE, QMessageBox.AcceptRole)
        discard = box.addButton(UNSAVED_DISCARD, QMessageBox.DestructiveRole)
        cancel = box.addButton(UNSAVED_CANCEL, QMessageBox.RejectRole)
        box.setDefaultButton(save)
        box.setEscapeButton(cancel)
        try:
            box.exec()
            clicked = box.clickedButton()
        finally:
            box.deleteLater()
        return "save" if clicked is save else ("discard" if clicked is discard else "cancel")

    # ------------------------------------------------------------------ lifetime
    def _shutdown(self) -> None:
        if not self._closed:
            self._closed = True
            try:
                self._timer.stop()
            except RuntimeError:
                pass
            try:
                # v0.44: the profile's cookie store outlives this dialog -- drop our connections so a late
                # cookie event never calls into a closed window (and the window can be collected).
                store = self.profile.cookieStore()
                store.cookieAdded.disconnect(self._added)
                store.cookieRemoved.disconnect(self._removed)
            except (RuntimeError, TypeError):
                pass

    def done(self, r: int) -> None:  # noqa: N802 - QDialog override (accept / reject / Esc end here)
        # v0.16: closing with a login on the page that was never saved asks first
        if (r != QDialog.Accepted and not self._closed and not self.verify and self.result != "saved"
                and self.unsaved_session()):
            choice = self._ask_unsaved()
            if choice == "cancel":
                return
            if choice == "save":
                self._save()                         # (closes the window itself when the login was saved)
                return
        self._shutdown()
        super().done(r)

    def closeEvent(self, ev) -> None:  # noqa: N802
        super().closeEvent(ev)                       # (reject -> done: the question above)
        if ev.isAccepted():
            self._shutdown()


class ManualLoginDialog(QDialog):
    """Lite build (no QtWebEngine): explain how to provide cookies (or paste token for token-login platforms)."""

    def __init__(self, platform: str, parent=None, settings: Optional[Settings] = None):
        super().__init__(parent)
        self.platform = platform
        self.s = _find_settings(parent, settings)
        label = PLATFORM_LABELS[Platform(platform)]
        self.setWindowTitle(f"登录 {label}")
        self.resize(560, 360)

        if platform in CK.TOKEN_LOGIN:
            self._build_token_ui(label)
            return

        info = QLabel(
            f"<b>精简版没有内置浏览器，无法在软件里直接登录 {label}。</b><br><br>"
            "可用以下方式提供登录状态。<br><br>"
            "<b>方式一：导出 cookies.txt</b><br>"
            f"1. 在电脑浏览器里正常登录 <a href=\"{LOGIN_URLS.get(platform, '')}\">{label}</a>；<br>"
            "2. 安装浏览器扩展 “Get cookies.txt LOCALLY” 或 “Cookie-Editor”，在该网站页面上导出 Netscape 格式的 "
            "cookies.txt；<br>"
            "3. 点下方「选择 cookies.txt…」，或到 设置 → 登录/Cookie 里把方式改为 “cookies.txt 文件” 并选中它。<br><br>"
            "<b>方式二：直接读取浏览器</b><br>"
            "在 Firefox 里登录后，点「使用 Firefox 的登录状态」（Windows 上新版 Chrome / Edge 的 Cookie 加密后往往读不出来）。"
            "<br><br>登录信息只保存在本机；建议使用小号。")
        info.setWordWrap(True)
        info.setOpenExternalLinks(True)
        info.setTextInteractionFlags(Qt.TextBrowserInteraction)

        pick = QPushButton("选择 cookies.txt…")
        pick.setObjectName("primary")
        pick.setDefault(True)
        pick.clicked.connect(self.pick_cookie_file)
        firefox = QPushButton("使用 Firefox 的登录状态")
        firefox.clicked.connect(self.use_browser)
        open_settings = QPushButton("打开设置 → 登录/Cookie")
        open_settings.clicked.connect(self.open_settings)
        cancel = QPushButton("关闭")
        cancel.clicked.connect(self.reject)
        row = QHBoxLayout()
        row.addWidget(pick)
        row.addWidget(firefox)
        row.addWidget(open_settings)
        row.addStretch(1)
        row.addWidget(cancel)

        lay = QVBoxLayout(self)
        self.setObjectName("ogStudioModal")
        from .studio.widgets import polish_studio_dialog, style_dialog_buttons
        polish_studio_dialog(self, lay, f"配置 {label} 登录状态")
        style_dialog_buttons(primary=(pick,), pill=(firefox, open_settings), ghost=(cancel,))
        lay.addWidget(info, 1)
        lay.addLayout(row)

    def _build_token_ui(self, label: str) -> None:
        if self.platform == "pan123":
            hint = (
                f"<b>{label} 使用网页令牌（authorToken）登录，cookies.txt 无法用于该平台。</b><br><br>"
                f"1. 在电脑浏览器里正常登录 <a href=\"{LOGIN_URLS.get(self.platform, '')}\">{label}</a>；<br>"
                "2. 按 F12 打开开发者工具 → Application / 应用程序 → Local Storage → 找到 <code>authorToken</code>；<br>"
                "3. 复制其值（支持裸 JWT、带引号或带 <code>Bearer </code> 前缀）粘贴到下方输入框并保存。<br><br>"
                "登录令牌只保存在本机；建议使用小号。")
            token_name = "123 云盘网页令牌"
        else:
            hint = (
                f"<b>{label} 使用网页令牌（refresh_token / token JSON）登录，cookies.txt 无法用于该平台。</b><br><br>"
                f"1. 在电脑浏览器里正常登录 <a href=\"{LOGIN_URLS.get(self.platform, '')}\">{label}</a>；<br>"
                "2. 按 F12 打开开发者工具 → Application / 应用程序 → Local Storage → 找到 <code>token</code>；<br>"
                "3. 复制整个 JSON 字符串或其中的 <code>refresh_token</code> 粘贴到下方输入框并保存。<br><br>"
                "登录令牌只保存在本机；建议使用小号。")
            token_name = "阿里云盘网页令牌"

        info = QLabel(hint)
        info.setWordWrap(True)
        info.setOpenExternalLinks(True)
        info.setTextInteractionFlags(Qt.TextBrowserInteraction)

        self.token_edit = QLineEdit()
        self.token_edit.setAccessibleName(token_name)
        self.token_edit.setEchoMode(QLineEdit.Password)
        self.token_edit.addAction(icons.icon("paste", role="muted"), QLineEdit.LeadingPosition)
        self.token_toggle_btn = QPushButton("显示")
        self.token_toggle_btn.setCheckable(True)
        self.token_toggle_btn.setProperty("pill", True)
        self.token_toggle_btn.toggled.connect(self._toggle_token_visibility)
        token_row = QHBoxLayout()
        token_row.setSpacing(6)
        token_row.addWidget(self.token_edit, 1)
        token_row.addWidget(self.token_toggle_btn)

        self.save_token_btn = QPushButton("保存令牌")
        self.save_token_btn.setObjectName("primary")
        self.save_token_btn.setDefault(True)
        self.save_token_btn.clicked.connect(lambda: self.apply_token())
        cancel = QPushButton("关闭")
        cancel.clicked.connect(self.reject)
        row = QHBoxLayout()
        row.addWidget(self.save_token_btn)
        row.addStretch(1)
        row.addWidget(cancel)

        lay = QVBoxLayout(self)
        self.setObjectName("ogStudioModal")
        from .studio.widgets import polish_studio_dialog, style_dialog_buttons
        polish_studio_dialog(self, lay, f"配置 {label} 访问令牌", "从已登录浏览器复制令牌，保存在本机")
        style_dialog_buttons(primary=(self.save_token_btn,), pill=(self.token_toggle_btn,), ghost=(cancel,))
        lay.addWidget(info, 1)
        lay.addLayout(token_row)
        lay.addLayout(row)

    def _toggle_token_visibility(self, visible: bool) -> None:
        if hasattr(self, "token_edit"):
            self.token_edit.setEchoMode(QLineEdit.Normal if visible else QLineEdit.Password)
        if hasattr(self, "token_toggle_btn"):
            self.token_toggle_btn.setText("隐藏" if visible else "显示")

    def apply_token(self, raw: Optional[str] = None) -> bool:
        """Validate and store a pasted token for token-login platforms (pan123 / aliyun)."""
        text = self.token_edit.text() if raw is None and hasattr(self, "token_edit") else str(raw or "")
        fields: dict = {}
        if self.platform == "pan123":
            tok = CK.parse_pan123_token(text)
            if not tok:
                QMessageBox.warning(self, "令牌无效", "请粘贴有效的 123 云盘 authorToken。")
                return False
            fields = {"authorToken": tok, "confirmed": True, "saved_at": time.time(), "ua": UA}
        elif self.platform == "aliyun":
            parsed = CK.parse_aliyun_token(text)
            if not parsed.get("refresh_token"):
                QMessageBox.warning(self, "令牌无效",
                                    "请粘贴有效的阿里云盘 refresh_token（20–128 位字母数字）或包含 refresh_token 的 token JSON。")
                return False
            fields = {
                "access_token": parsed.get("access_token", ""),
                "refresh_token": parsed["refresh_token"],
                "nickname": parsed.get("nickname", ""),
                "confirmed": True,
                "saved_at": time.time(),
                "ua": UA,
            }
        else:
            return False
        undo = before_first_login(self, self.platform, "export")
        CK.write_login_meta(self.platform, replace=True, **fields)
        if not CK.has_token_login(self.platform):
            if callable(undo):
                undo()
            QMessageBox.warning(self, "保存失败", "无法保存令牌，请检查目录写入权限。")
            return False
        try:
            login_guard.release(self.platform)
        except Exception:  # noqa: BLE001
            pass
        use_saved_login(self, self.platform)
        login_saved(self, self.platform)
        self.accept()
        return True

    # ------------------------------------------------------------------ actions
    def _set_cookie(self, how: str, **changes) -> bool:
        """Store the cookie choice and save.  v0.13: the main window's 小号 gate runs first (``how``: "file" /
        "browser"), before the login is in use; a choice that could not be saved is not kept and the gate is undone."""
        undo = before_first_login(self, self.platform, how)
        old = self.s.cookies.get(self.platform)
        c = dict(old or {})
        c.setdefault("mode", "auto")
        c.setdefault("browser", "firefox")
        c.setdefault("file", "")
        c.update(changes)
        self.s.cookies[self.platform] = c
        try:
            self.s.save()
        except OSError as e:
            if old is None:
                self.s.cookies.pop(self.platform, None)
            else:
                self.s.cookies[self.platform] = old
            if callable(undo):
                undo()
            QMessageBox.warning(self, "保存失败", f"无法保存 Cookie 设置：{e}")
            return False
        login_saved(self, self.platform)                 # v0.16: 「重试 N 个等待登录的任务」
        return True

    def apply_cookie_file(self, path: str) -> None:
        """Store ``path`` as this platform's cookies.txt (mode "file") and close the dialog."""
        if self._set_cookie("file", mode="file", file=path):
            self.accept()

    def pick_cookie_file(self) -> None:
        f, _ = QFileDialog.getOpenFileName(self, f"选择 {PLATFORM_LABELS[Platform(self.platform)]} 的 cookies.txt",
                                           "", "Cookie 文件 (*.txt);;所有文件 (*)")
        if f:
            self.apply_cookie_file(f)

    def use_browser(self, browser: str = "firefox") -> None:
        if self._set_cookie("browser", mode="browser", browser=browser):
            self.accept()

    def open_settings(self) -> None:
        open_main_settings = _window_hook(self, "_open_settings_tab")
        if open_main_settings is not None:
            if open_main_settings("cookie"):
                self.accept()
            return
        from .settings_dialog import SettingsDialog

        if SettingsDialog(self.s, self, tab="cookie").exec():
            # v0.13: 设置 wrote the cookie choice itself: a first login made there is looked at right away
            after_login_change(self, LOGIN_PLATFORMS)
            self.accept()


def check_text(check: Optional[dict]) -> str:
    """登录管理's 最近检查 column from the meta's ``check`` ('' when there was none)."""
    if not isinstance(check, dict) or not check.get("state"):
        return ""
    state = str(check.get("state"))
    head = CK.CHECK_STATE_TEXT.get(state, state)
    nick = str(check.get("nickname") or "").strip()
    if state == "logged_in" and nick:
        head = f"已登录：{nick}"
    try:
        at = float(check.get("at") or 0)
        when = time.strftime("%m-%d %H:%M", time.localtime(at)) if at > 0 else ""
    except (TypeError, ValueError, OSError, OverflowError):
        when = ""
    listed = check.get("listed")
    extra = f" · 试列 {listed} 个文件" if isinstance(listed, int) and listed > 0 else ""
    return head + extra + (f" · {when}" if when else "")


ROW_TOGGLE = "loginRowToggle"           # 登录管理's 登录 / 退出登录 button of a row (the cell widget itself)


def _row_qss(_theme: str) -> str:
    # the cell's button keeps a gap to the 状态 text before it and to the rows above and below (also at 150 %)
    return f"QPushButton#{ROW_TOGGLE} {{ margin: 3px 4px 3px 8px; }}"


try:
    from . import theme as _theme_mod

    _theme_mod.register_qss("login_rows", _row_qss)
except Exception:  # noqa: BLE001 - the plain look then
    pass


class LoginManager(QDialog):
    """List of platforms with login status, account, last check and the login / logout / 重新登录 / 检查登录
    buttons."""

    COLUMNS = ["平台", "状态", "", "账号", "最近检查", ""]
    COL_ACCOUNT, COL_CHECK, COL_ACTIONS = 3, 4, 5

    def __init__(self, parent=None, settings: Optional[Settings] = None):
        super().__init__(parent)
        self.s = _find_settings(parent, settings)
        self.setWindowTitle("登录管理")
        self.resize(980, 620)                    # v0.42: 表格 + 凭据详情 + 其他来源入口（主体可滚动）
        if webengine_available():
            text = ("蓝奏可匿名取链，其他网盘需先登录。公开内容通常无需登录，匿名下载失败时可登录对应平台。\n"
                    "浏览器会话不会自动同步。在此登录后，会话保存在本机，下载时自动使用。\n"
                    "检查登录使用下载任务的 Cookie、浏览器标识和网络。抖音、小红书、B站联网核对，其他仅核对本地 Cookie。")
        else:
            text = ("蓝奏可匿名取链，其他网盘需先登录。公开内容通常无需登录，匿名下载失败时可提供登录状态。\n"
                    "精简版无内置浏览器，浏览器会话不会自动同步。可用「设置 Cookie」导入 cookies.txt 或读取 Firefox 会话。")
        info = QLabel(text)
        info.setWordWrap(True)
        self.login_groups = QLabel("可填写主页链接，仅试列前 2 条，不下载。Instagram 只核对本地 Cookie。")
        self.login_groups.setObjectName("loginNetdiskNote")
        self.login_groups.setWordWrap(True)
        self.table = QTableWidget(len(LOGIN_PLATFORMS), len(self.COLUMNS))
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        self.table.verticalHeader().setVisible(False)
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(self.COL_CHECK, QHeaderView.Stretch)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.url_edit = QLineEdit()
        self.url_edit.setAccessibleName("用于检查登录的主页链接（可选）")
        self.url_edit.addAction(icons.icon("paste", role="muted"), QLineEdit.LeadingPosition)
        self.check_status = QLabel("")
        self.check_status.setWordWrap(True)
        # v0.42 凭据中心：表格契约不变；其下加「选中平台凭据详情」只读检视面板与电子书 / 音乐来源凭据入口，
        # 整体放进可滚动主体（小屏幕不裁切）。凭据存储与引擎零改动，这里只做聚合展示与入口复用。
        self.detail = QLabel("")
        self.detail.setObjectName("loginDetail")
        self.detail.setWordWrap(True)
        self.detail.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.other_sources = self._build_other_sources()
        content = QWidget()
        lay = QVBoxLayout(content)
        lay.addWidget(info)
        lay.addWidget(self.login_groups)
        lay.addWidget(self.table)
        lay.addWidget(self.url_edit)
        lay.addWidget(self.check_status)
        lay.addWidget(self._section_label("凭据详情"))
        lay.addWidget(self.detail)
        lay.addWidget(self._section_label("其他来源凭据"))
        lay.addWidget(self.other_sources)
        scroll = QScrollArea()
        scroll.setObjectName("loginScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidget(content)
        outer = QVBoxLayout(self)
        self.setObjectName("ogStudioModal")
        from .studio.widgets import polish_studio_dialog, style_dialog_buttons
        polish_studio_dialog(
            self,
            outer,
            "登录与凭据管理",
            "统一查看各平台 Cookie 会话、验证状态与其他媒体来源凭据",
        )
        outer.addWidget(scroll)
        close = QPushButton("关闭")
        close.clicked.connect(self.accept)
        # v0.16: 我使用的平台 (the other rows behind 「显示全部平台（N）」)
        self.show_all_btn = ShowAllButton(self)
        self.show_all_btn.add_table(self.table, LOGIN_PLATFORMS)
        self.show_all_btn.set_visible_platforms(scope_of(self))
        style_dialog_buttons(primary=(close,), pill=(self.show_all_btn,))
        bottom = QHBoxLayout()
        bottom.addWidget(self.show_all_btn)
        bottom.addStretch(1)
        bottom.addWidget(close)
        outer.addLayout(bottom)
        self.table.currentItemChanged.connect(lambda _cur, _prev: self._update_detail())
        self._workers: list = []
        self._check_buttons: dict[str, QPushButton] = {}
        self._relogin_buttons: dict[str, QPushButton] = {}
        self._shut = False
        self.refresh()
        self._update_detail()

    def refresh(self):
        # (我使用的平台 afresh: a login saved here makes its platform one in use)
        self.show_all_btn.set_visible_platforms(scope_of(self))
        for i, p in enumerate(LOGIN_PLATFORMS):
            label = PLATFORM_LABELS[Platform(p)]
            item = QTableWidgetItem(label)
            if p in ("lanzou",):
                item.setToolTip("免登录，提取码在抓取页填写")
            elif p in ("quark", "uc", "baidu", "pan123", "aliyun"):
                item.setToolTip("登录后可取链")
            self.table.setItem(i, 0, item)
            try:
                hold = login_guard.held(p)
            except Exception:  # noqa: BLE001 - a broken guard file holds nothing
                hold = None
            state = QTableWidgetItem(cookie_status(p, self.s) + (" · ⚠️ 需要人工验证" if hold else ""))
            if hold:
                reason = str(hold.get("reason") or "").strip()
                state.setToolTip(f"带登录的 {label} 任务已暂停" + (f"（{reason[:120]}）" if reason else "")
                                 + "：点「处理验证」，在窗口里完成验证后自动继续")
            self.table.setItem(i, 1, state)
            logged = is_logged_in(p)
            if logged:
                text = "退出登录"
            elif webengine_available():
                text = "登录"
            else:
                text = "设置令牌" if p in CK.TOKEN_LOGIN else "设置 Cookie"
            w = QPushButton(text)
            if logged:
                set_tier(w, "danger")                # (v0.16: 退出登录 is a danger button)
            w.clicked.connect(lambda _=False, pp=p: self._toggle(pp))
            w.setObjectName(ROW_TOGGLE)                 # (a gap to the 状态 text and to the rows: _row_qss)
            self.table.setCellWidget(i, 2, w)
            meta = CK.read_login_meta(p)
            acc = QTableWidgetItem(CK.account_text(p) if logged else "")
            if logged and meta.get("saved_at"):
                try:
                    acc.setToolTip("保存于 " + time.strftime("%Y-%m-%d %H:%M", time.localtime(float(meta["saved_at"]))))
                except (TypeError, ValueError, OSError, OverflowError):
                    pass
            self.table.setItem(i, self.COL_ACCOUNT, acc)
            chk = QTableWidgetItem(check_text(meta.get("check")))
            if isinstance(meta.get("check"), dict):
                chk.setToolTip(str(meta["check"].get("detail") or ""))
            self.table.setItem(i, self.COL_CHECK, chk)
            self.table.setCellWidget(i, self.COL_ACTIONS, self._actions(p, logged, held=bool(hold)))
        self.table.resizeColumnsToContents()
        self.table.resizeRowsToContents()        # (the row buttons with a gap above and below, also at 150 %)
        settle_default(self, None)               # v0.16: Enter presses nothing (the row buttons are new each time)

    def focus_platform(self, key: str) -> None:
        """Select one existing row. Expands 「显示全部平台」 if the row is hidden."""
        if key not in LOGIN_PLATFORMS:
            return
        row = LOGIN_PLATFORMS.index(key)
        if self.table.isRowHidden(row) and not self.show_all_btn.show_all:
            self.show_all_btn.toggle()
        self.table.selectRow(row)
        item = self.table.item(row, 0)
        if item is not None:
            self.table.scrollToItem(item)
        self._update_detail()

    def _actions(self, p: str, logged: bool, held: bool = False) -> QWidget:
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(4, 2, 4, 2)
        h.setSpacing(6)
        if webengine_available():
            re_btn = QPushButton("重新登录")
            re_btn.setToolTip("清空内置浏览器会话，保留已存登录")
            re_btn.setEnabled(logged)
        elif p in CK.TOKEN_LOGIN:
            re_btn = QPushButton("重新设置令牌")
            re_btn.setToolTip("保存新令牌前，原登录保持不变")
            re_btn.setEnabled(logged)
        else:                                    # lite build: no browser session to clear, the login is a cookies.txt
            re_btn = QPushButton("重新设置 Cookie")
            re_btn.setToolTip("重新选择会话来源，确认后替换")
            # v0.13: a lite login is a picked cookies.txt / the browser's cookies, never the full build's export
            re_btn.setEnabled(logged or _lite_login(p, self.s))
        re_btn.clicked.connect(lambda _=False, pp=p: self._relogin(pp))
        verify = getattr(self.parent(), "_verify_from_notice", None)
        if held and callable(verify):
            # the way to 「处理验证」 that never goes away (the hold's notice / balloon may be gone, its task archived)
            v_btn = QPushButton("处理验证")
            v_btn.setToolTip("完成滑块或验证码后自动继续")
            v_btn.clicked.connect(lambda _=False, pp=p: self._verify(pp))
            h.addWidget(v_btn)
        chk = QPushButton("检查登录")
        chk.setToolTip("核对下载时使用的登录，不下载")
        chk.clicked.connect(lambda _=False, pp=p: self._check(pp))
        h.addWidget(re_btn)
        h.addWidget(chk)
        self._relogin_buttons[p], self._check_buttons[p] = re_btn, chk
        return w

    def _toggle(self, p):
        if is_logged_in(p):
            if not confirm_logout(self, p):  # v0.16: asks first, 「取消」 is the default
                return
            logout(p, self.s, keep_choice=True)   # use the live source; preserve file/browser choice
        else:
            dlg = LoginBrowser(p, self, self.s)
            dlg.exec()
            # v0.44: like _relogin -- don't leak the dialog (a test double may lack deleteLater)
            delete = getattr(dlg, "deleteLater", None)
            if callable(delete):
                delete()
        self.refresh()

    def _verify(self, p: str) -> None:
        """「处理验证」 of a held platform: the main window's handler (login window in verify mode, then the waiting
        tasks continue)."""
        verify = getattr(self.parent(), "_verify_from_notice", None)
        if callable(verify):
            verify(p)
        self.refresh()

    def _relogin(self, p: str) -> None:
        """One step instead of 退出登录 + 登录: an empty browser session, the login page, the old export kept until
        the new login is saved."""
        reset_web_profile(p)
        dlg = LoginBrowser(p, self, self.s)
        dlg.exec()
        dlg.deleteLater()
        self.refresh()

    # ------------------------------------------------------------------ 检查登录
    def _profile_url_for(self, p: str) -> str:
        url = self.url_edit.text().strip()
        if not url:
            return ""
        try:
            from ..core.router import classify

            return url if classify(url).platform.value == p else ""
        except Exception:  # noqa: BLE001
            return ""

    def _check(self, p: str) -> None:
        from .qthreads import FnWorker

        if self._shut:
            return
        label = PLATFORM_LABELS[Platform(p)]
        blocked = CK.login_check_block(p, self.s, getattr(self.parent(), "sched", None))
        if blocked:
            self.check_status.setText(f"{label}：{blocked}（未联网）")
            self.check_status.setToolTip(blocked)
            return
        url = self._profile_url_for(p)
        self.check_status.setText(f"正在检查 {label} 的登录状态…" + ("（并试列主页前 2 条）" if url else ""))
        btn = self._check_buttons.get(p)
        if btn is not None:
            btn.setEnabled(False)
        s = self.s
        # no Qt parent (see qthreads); abandon=True: check_login only uses requests / a worker process, can hang in
        # DNS or 20-30 s timeouts and never polls stop(), so closing the window or quitting must not wait on it
        w = FnWorker(lambda stop: CK.check_login(p, s, url), abandon=True)
        QObject.connect(
            w,
            SIGNAL("done(PyObject,PyObject)"),
            self,
            lambda res, err, p=p, w=w: self._check_done(p, w, res, err),
            Qt.QueuedConnection,
        )
        self._workers.append(w)
        w.start()

    def _check_done(self, p: str, w, res, err) -> None:
        from .qthreads import release

        if w in self._workers:
            self._workers.remove(w)
        release(w)
        if self._shut:
            return
        label = PLATFORM_LABELS[Platform(p)]
        if err or res is None:
            self.check_status.setText(f"{label}：检查失败（{err or '无结果'}）")
            self.check_status.setToolTip("")
        else:
            # the line stays readable; what was asked and what it answered (endpoint names …) is in the tooltip
            self.check_status.setText(f"{label}：{res.text()}")
            self.check_status.setToolTip(str(res.detail or ""))
        self.refresh()

    def wait_idle(self, timeout: float = 60.0) -> bool:
        """Process events until every check finished (tests).  True when idle."""
        from PySide6.QtWidgets import QApplication

        t0 = time.monotonic()
        while self._workers and time.monotonic() - t0 < timeout:
            QApplication.processEvents()
            time.sleep(0.01)
        QApplication.processEvents()
        return not self._workers

    # ------------------------------------------------------------------ lifetime
    def shutdown(self) -> None:
        if self._shut:
            return
        self._shut = True
        from .qthreads import disconnect_all, release

        for w in list(self._workers):
            w.cancel()
            disconnect_all(w.done)
            release(w)
        self._workers.clear()

    def done(self, r: int) -> None:  # noqa: N802 - QDialog override
        self.shutdown()
        super().done(r)

    def closeEvent(self, ev) -> None:  # noqa: N802
        self.shutdown()
        super().closeEvent(ev)

    # ------------------------------------------------------------------ v0.42 凭据中心（只读聚合，不改凭据存储）
    def _section_label(self, text: str) -> QLabel:
        lab = QLabel(text)
        lab.setObjectName("loginSection")
        f = lab.font()
        f.setBold(True)
        lab.setFont(f)
        return lab

    def _build_other_sources(self) -> QWidget:
        """电子书 / 音乐来源的凭据入口：只读说明 + 打开既有「来源管理 / 来源连接」。复用宿主入口，不碰凭据。"""
        box = QWidget()
        v = QVBoxLayout(box)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(8)
        self._other_labels: dict[str, QLabel] = {}
        rows = (
            ("ebooks", "电子书", "公开书源匿名可用；Z-Library 匿名仅书目，下载需在「来源连接」中自行登录。",
             "管理书源 / 来源连接…"),
            ("music", "音乐", "内置 6 个公开音源匿名可用；青听（QingMusic）线路需配置接口后启用。",
             "管理音源…"),
        )
        for kind, title, desc, btn_text in rows:
            card = QWidget()
            card.setObjectName("loginSourceCard")
            h = QHBoxLayout(card)
            h.setContentsMargins(12, 10, 12, 10)
            h.setSpacing(12)
            lab = QLabel(f"<b>{title}</b>　{desc}")
            lab.setWordWrap(True)
            lab.setTextInteractionFlags(Qt.TextSelectableByMouse)
            btn = QPushButton(btn_text)
            btn.setAutoDefault(False)
            btn.setDefault(False)
            btn.clicked.connect(lambda _=False, k=kind: self._open_sources(k))
            h.addWidget(lab, 1)
            h.addWidget(btn, 0, Qt.AlignTop)
            v.addWidget(card)
            self._other_labels[kind] = lab
        return box

    def _open_sources(self, kind: str) -> None:
        """打开宿主的来源管理（音乐 / 电子书）；宿主缺该入口时静默 no-op（如测试替身）。"""
        opener = getattr(self.parent(), "_open_collection_sources", None)
        if callable(opener):
            try:
                opener(kind)
            except Exception:  # noqa: BLE001 - 入口失败不影响凭据中心本身
                pass

    def _update_detail(self) -> None:
        """选中平台的凭据明细（只读）：任务实际来源 + Cookie 到期 / 剩余 / 数量 / 账号 / 保存与检查时间。"""
        row = self.table.currentRow()
        if row < 0 or row >= len(LOGIN_PLATFORMS) or self.table.isRowHidden(row):
            row = next((i for i in range(len(LOGIN_PLATFORMS)) if not self.table.isRowHidden(i)), -1)
        if row < 0:
            self.detail.setText("暂无可见平台。点「显示全部平台」可查看全部平台的凭据。")
            return
        p = LOGIN_PLATFORMS[row]
        label = PLATFORM_LABELS[Platform(p)]
        try:
            st = CK.cookie_status(p, self.s)
        except Exception:  # noqa: BLE001 - 明细永不抛错
            st = None
        meta = CK.read_login_meta(p)
        lines = [f"<b>{label}</b>", f"任务实际来源：{cookie_status(p, self.s)}"]
        if st is not None:
            lines.append(f"凭据来源：{st.source_text}")
            lines.append(f"Cookie 状态：{st.state_text}")
            if st.earliest_expiry:
                day = time.strftime("%Y-%m-%d", time.localtime(st.earliest_expiry))
                tail = f"剩余 {st.days_left} 天" if (st.days_left is not None and st.days_left >= 0) else "已过期"
                lines.append(f"到期时间：{day}（{tail}）")
            elif st.source in ("login", "file") and st.state in ("ok", "soon"):
                lines.append("到期时间：会话 Cookie（无固定到期）")
            if st.count:
                lines.append(f"Cookie 数量：{st.count}")
            if st.missing:
                lines.append("缺少关键 Cookie：" + "、".join(st.missing))
        acct = CK.account_text(p)
        if acct:
            lines.append(f"账号：{acct}")
        if meta.get("saved_at"):
            lines.append(f"保存时间：{meta['saved_at']}")
        chk = check_text(meta.get("check"))
        if chk:
            lines.append(f"最近检查：{chk}")
        if st is not None and st.source == "none" and not is_logged_in(p):
            lines.append("尚未配置登录：点该行「登录 / 设置 Cookie」开始。")
        self.detail.setText("<br>".join(lines))
