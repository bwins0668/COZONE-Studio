"""The real login window (QtWebEngine) against a fake 小红书 site on 127.0.0.1, offline (v0.11 G4).

tests/gui_scripts/login_window_real.py runs in a child process (QtWebEngine never loads into pytest) and prints
what happened.  Checked: a fresh per-platform profile starts from the existing export; a visitor page (which gets
a guest ``web_session`` too) is shown as 「当前是游客」 and never overwrites the export; the logged-in page shows
「已登录：<昵称>」 and is exported atomically with its HttpOnly session cookie (expiry 0), an expiring cookie and an
HttpOnly one with Expires, plus the meta (nickname, confirmed, UA); a saved login lifts a 「需要人工验证」 hold; the
「处理验证」 window refuses on a captcha page and continues on a logged-in one; 退出登录 of one platform forgets only
that platform's browser session (the other profile keeps sending its cookie).
In-process (no QtWebEngine): 「检查登录」 per platform with faked sessions (B站 nav, 小红书 page state, 抖音
user/profile/self, local only for the rest, the optional dry run of a profile) and the 登录管理 table (account,
最近检查, 重新登录, 检查登录).
"""
from __future__ import annotations

import importlib.util
import json

import pytest


def _webengine() -> bool:
    try:
        return importlib.util.find_spec("PySide6.QtWebEngineWidgets") is not None
    except (ImportError, ValueError):
        return False


@pytest.fixture(scope="module")
def result(request, tmp_path_factory) -> dict:
    if not _webengine():
        pytest.skip("QtWebEngine (完整版组件) 未安装")
    import os
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    appdata = tmp_path_factory.mktemp("login_real_appdata")
    # USERPROFILE is the session's temp profile (tests/conftest.py, inherited): Qt resolves its known folders from it
    # (AppData\Roaming\python\QtWebEngine\OmniGrab-<platform>, a profile's default storage, made before
    # setPersistentStoragePath) - never in the real user profile
    env = dict(os.environ, PYTHONPATH=str(root), QT_QPA_PLATFORM="offscreen", PYTHONIOENCODING="utf-8",
               PYTHONUTF8="1", APPDATA=str(appdata), OG_TEST_HOME=str(appdata))
    p = subprocess.run([sys.executable, "-X", "utf8", str(root / "tests" / "gui_scripts" / "login_window_real.py")],
                       cwd=str(root), env=env, capture_output=True, timeout=300)
    out = p.stdout.decode("utf-8", "replace")
    assert p.returncode == 0 and "LOGIN WINDOW REAL OK" in out, \
        f"exit {p.returncode}\n{out}\n{p.stderr.decode('utf-8', 'replace')[-3000:]}"
    line = next(ln for ln in out.splitlines() if ln.startswith("RESULT "))
    return json.loads(line[len("RESULT "):])


def test_visitor_never_overwrites_the_export(result):
    r = result
    assert r["seeded"], "a new profile starts from the exported login"
    assert r["guest_state"] == "guest" and r["guest_has_session"] is True
    assert r["guest_label"] == "当前是游客，请先扫码登录"
    assert r["guest_save"] == "guest" and r["export_after_guest"] and r["guest_meta"] == {}
    assert r["still_held_after_guest"], "nothing was saved: the hold stays"
    assert r["guest2_state"] == "guest" and r["guest2_save"] == "guest" and r["export_kept"]


def test_unconfirmed_state_never_replaces_a_saved_login(result):
    """小红书 gives visitors a web_session too: a page that does not say who is logged in must not overwrite a
    working export; without a saved login it may still be saved, marked 未确认 (review fix)."""
    r = result
    assert r["unknown_state"] == "unknown" and "还不能确认是否已登录" in r["unknown_label"]
    assert r["unknown_save"] == "unknown" and r["export_kept_unknown"]
    assert ("warning", "未能确认登录") in [tuple(m) for m in r["messages"]]
    assert r["first_unknown_save"] == "saved" and r["first_unknown_confirmed"] is False


def test_login_is_shown_and_exported_atomically(result):
    r = result
    assert r["login_state"] == "logged_in" and r["login_label"] == "已登录：本地小号"
    assert r["login_save"] == "saved" and r["dialog_result"] == "saved" and r["atomic"]
    ex = r["export"]
    assert {"web_session", "a1", "id_token"} <= set(ex) and all(v["domain"] == "127.0.0.1" for v in ex.values())
    assert ex["web_session"]["value"] == "sess-login" and ex["id_token"]["value"] == "tok-123"
    assert r["session_cookie_expiry_zero"] and r["a1_expires_later"] and r["id_token_expires_2031"]
    from cozone.gui.login_dialog import UA

    assert r["meta"] == {"nickname": "本地小号", "confirmed": True, "ua": UA, "site": "127.0.0.1"}
    assert r["held_after_login"] is False, "a saved login lifts the 需要人工验证 hold"
    assert ("info", "已保存") in [tuple(m) for m in r["messages"]]


def test_verify_window(result):
    r = result
    assert r["verify_on_captcha"]["enabled"] is False and "验证" in r["verify_on_captcha"]["label"]
    assert r["verify_save_on_captcha"] == "verify"
    assert r["verify_after"]["enabled"] is True and "验证已通过" in r["verify_after"]["label"]
    assert "本地小号" in r["verify_after"]["label"] and r["verify_save_after"] == "saved"


def test_logout_forgets_only_its_own_platform(result):
    r = result
    assert r["x_save"] == "saved"
    before, after = r["before"], r["after"]
    assert "web_session=sess-login" in before["xhs"] and "auth_token" not in before["xhs"]
    assert "auth_token=xtok" in before["x"] and "web_session" not in before["x"]
    assert "web_session" not in after["xhs"] and "a1=" not in after["xhs"], after["xhs"]
    assert "auth_token=xtok" in after["x"], "the other platform's browser session is untouched"
    f = r["files_after_logout"]
    assert f == {"xhs_export": False, "xhs_meta": False, "x_export": True, "x_profile_dir": True}
    assert "x" in r["profiles"]


# ============================================================ 登录管理 + 检查登录, in-process (no QtWebEngine)
XHS_PROFILE = "https://www.xiaohongshu.com/user/profile/5f3c1a2b0000000001001234?xsec_token=AB%3D&xsec_source=pc_note"


class _Resp:
    def __init__(self, status=200, text="", url="", js=None):
        self.status_code, self.text, self.url, self._js = status, text, url, js

    def json(self):
        if self._js is None:
            raise ValueError("no json")
        return self._js


class _Sess:
    """``requests.Session`` stand-in: answers by URL, records requests (url, headers, proxies)."""

    def __init__(self, answer, cookies=()):
        import requests

        self.answer, self.calls, self.closed = answer, [], False
        self.cookies = requests.cookies.RequestsCookieJar()
        for name, dom in cookies:
            self.cookies.set(name, "v", domain=dom, path="/")

    def get(self, url, **kw):
        self.calls.append(url)
        return self.answer(url)

    def close(self):
        self.closed = True


@pytest.fixture
def lite(monkeypatch, fresh_appdata):
    from cozone.gui import login_dialog as ld

    monkeypatch.setattr(ld, "_webengine", False)          # never import QtWebEngine into pytest
    return ld


def _write_login(platform: str, name: str, domain: str) -> None:
    from cozone.core.settings import login_cookie_file

    login_cookie_file(platform).write_text(
        f"# Netscape HTTP Cookie File\n{domain}\tTRUE\t/\tTRUE\t0\t{name}\tdummy\n", "utf-8")


def test_check_login_bilibili(lite, monkeypatch):
    from cozone.core import cookies as CK
    from cozone.core.settings import Settings
    from cozone.engines import base

    made = []

    def sess(answer):
        def make(spec, headers=None):
            s = _Sess(answer)
            made.append((spec, headers, s))
            return s
        return make

    s = Settings.load()
    s.proxy, s.use_system_proxy = "http://user:secret@127.0.0.1:7890", False
    monkeypatch.setattr(base, "make_session", sess(lambda url: _Resp(200, js={"code": 0, "data": {
        "isLogin": True, "uname": "B站小号", "mid": 123}}, url=url)))
    r = CK.check_login("bilibili", s)
    assert (r.state, r.nickname) == ("logged_in", "B站小号") and r.site == "api.bilibili.com"
    assert r.egress == "代理 http://127.0.0.1:7890" and "secret" not in r.text()
    spec, headers, sess_obj = made[-1]
    assert sess_obj.calls == ["https://api.bilibili.com/x/web-interface/nav"] and sess_obj.closed
    assert spec.proxy == s.proxy_for("bilibili") and headers["Referer"] == "https://www.bilibili.com/"
    assert CK.read_login_meta("bilibili")["check"]["state"] == "logged_in", "recorded as 最近检查"
    monkeypatch.setattr(base, "make_session", sess(lambda url: _Resp(200, js={"code": -101, "message": "账号未登录",
                                                                             "data": {"isLogin": False}}, url=url)))
    r = CK.check_login("bilibili", s, record=False)
    assert r.state == "guest" and "-101" in r.detail and r.text().startswith("未登录 / 游客")
    monkeypatch.setattr(base, "make_session", sess(lambda url: _Resp(412, "blocked", url=url)))
    assert CK.check_login("bilibili", s, record=False).state == "error"

    def boom(url):
        raise OSError("network down")
    monkeypatch.setattr(base, "make_session", sess(boom))
    r = CK.check_login("bilibili", s, record=False)
    assert r.state == "error" and "network down" in r.detail


def test_check_login_xiaohongshu(lite, monkeypatch):
    from cozone.core import cookies as CK
    from cozone.core.settings import Settings
    from cozone.engines import base
    from cozone.engines import xiaohongshu_engine as XE

    def page(state):
        return "<script>window.__INITIAL_STATE__=" + __import__("json").dumps(state) + "</script>"

    logged_state = {"user": {"loggedIn": True, "userInfo": {"nickname": "红薯小号"}}}
    answers = {"logged": lambda url: _Resp(200, page(logged_state), url),
               "guest": lambda url: _Resp(200, page({"user": {"loggedIn": False}}), url),
               "login": lambda url: _Resp(200, "", "https://www.xiaohongshu.com/login?redirectPath=x"),
               "captcha": lambda url: _Resp(200, "", "https://www.xiaohongshu.com/website-login/captcha?verifyBiz=461")}
    s = Settings.load()
    seen = {}

    def logged_session(spec, headers=None):
        seen["login"] = _Sess(answers[seen["mode"]], cookies=[("web_session", ".rednote.com")])
        return seen["login"]

    def anon(spec):
        seen["anon"] = _Sess(answers[seen["mode"]])
        return seen["anon"]
    monkeypatch.setattr(base, "make_session", logged_session)
    monkeypatch.setattr(XE, "anonymous_session", anon)
    seen["mode"] = "logged"
    r = CK.check_login("xiaohongshu", s, record=False)
    assert (r.state, r.nickname) == ("logged_in", "红薯小号")
    assert seen["login"].calls == ["https://www.rednote.com/explore"], "the site that holds the login"
    seen["mode"] = "guest"
    assert CK.check_login("xiaohongshu", s, record=False).state == "guest"
    seen["mode"] = "captcha"
    assert CK.check_login("xiaohongshu", s, record=False).state == "verify"
    # no web_session at all: a visitor session like the engine's (fresh device ids, never the stored login)

    def plain(spec, headers=None):
        seen["plain"] = _Sess(answers[seen["mode"]], cookies=[("a1", ".xiaohongshu.com")])
        return seen["plain"]
    monkeypatch.setattr(base, "make_session", plain)
    seen["mode"] = "login"
    r = CK.check_login("xiaohongshu", s, record=False)
    assert r.state == "guest" and "登录页" in r.detail and seen["plain"].closed and seen["anon"].calls


def test_check_login_douyin_and_others(lite, monkeypatch):
    from cozone.core import cookies as CK
    from cozone.core.settings import Settings
    from cozone.engines import dy_sign

    s = Settings.load()
    calls = []

    class _Cl:
        def __init__(self, proxy=None, cookiejar=None, **kw):
            self.jar = cookiejar

        def open(self, url, timeout=45):
            calls.append(("open", url))

        def get_json(self, path, params, timeout=0, retries=3):
            calls.append(("get", path, retries))
            return {"status_code": 0, "user": {"nickname": "抖音小号"}}

        def close(self):
            calls.append(("close",))
    monkeypatch.setattr(dy_sign, "DyClient", _Cl)
    r = CK.check_login("douyin", s, record=False)
    assert r.state == "guest" and calls == [], "no login cookie: no request at all"
    _write_login("douyin", "sessionid", ".douyin.com")
    r = CK.check_login("douyin", s, record=False)
    assert (r.state, r.nickname) == ("logged_in", "抖音小号")
    assert calls == [("open", "https://www.douyin.com/"), ("get", "/aweme/v1/web/user/profile/self/", 1), ("close",)]
    # other platforms: the local cookie state only, never the network
    _write_login("instagram", "sessionid", ".instagram.com")
    r = CK.check_login("instagram", s, record=False)
    assert r.state == "local" and "未联网" in r.detail and "正常" in r.detail


def test_check_login_profile_dry_run(lite, monkeypatch):
    from cozone.core import cookies as CK
    from cozone.core import health
    from cozone.core.settings import Settings
    from cozone.engines import base

    monkeypatch.setattr(base, "make_session", lambda spec, headers=None: _Sess(
        lambda url: _Resp(200, js={"code": 0, "data": {"isLogin": False}}, url=url)))
    got = []

    def runner(spec):
        got.append(spec)
        return health.ProbeResult(True, None, "解析到 5 个文件")
    s = Settings.load()
    r = CK.check_login("bilibili", s, "https://space.bilibili.com/2", runner=runner)
    (spec,) = got
    assert spec.url == "https://space.bilibili.com/2" and spec.options.dry_run and spec.options.max_items == 2
    assert spec.cookies == s.cookie_spec("bilibili") and spec.proxy == s.proxy_for("bilibili")
    assert r.listed == 5 and "试列 2 条：解析到 5 个文件" in r.text()
    assert not list(health.probe_dir().glob("run-*")), "the probe's scratch dir is removed"
    r = CK.check_login("bilibili", s, "https://space.bilibili.com/2",
                       runner=lambda spec: health.ProbeResult(False, "need_login", "需要登录"))
    assert r.listed is None and r.list_msg == "失败：需要登录"


def test_check_login_of_a_local_only_platform_names_the_route_of_its_trial_listing(lite):
    """scheduler-6 / ui-6: 直连 / 代理 stays off the line of a check that sent nothing, but a 试列 does go online - its
    route belongs on the line (and the tooltip no longer says 未联网 alone)."""
    from cozone.core import cookies as CK
    from cozone.core import health
    from cozone.core.settings import Settings

    got = []

    def runner(spec):
        got.append(spec)
        return health.ProbeResult(True, None, "解析到 5 个文件")
    s = Settings.load()
    s.proxy = "http://127.0.0.1:7890"
    r = CK.check_login("x", s, "https://x.com/og_fake/", record=False, runner=runner)
    assert r.state == "local" and got[0].proxy == "http://127.0.0.1:7890" and got[0].options.dry_run
    assert r.text() == "只核对了本地 Cookie · 试列 2 条：解析到 5 个文件 · 代理 http://127.0.0.1:7890"
    assert "（未联网）" not in r.detail and "试列经代理 http://127.0.0.1:7890" in r.detail
    r = CK.check_login("x", s, "https://x.com/og_fake/", record=False,
                       runner=lambda spec: health.ProbeResult(False, "rate_limited", "429"))
    assert r.text().endswith("试列 2 条：失败：429 · 代理 http://127.0.0.1:7890"), "a failed 试列 says its route too"
    r = CK.check_login("x", s, record=False)
    assert r.text() == "只核对了本地 Cookie" and "（未联网）" in r.detail


def test_login_manager_rows_check_and_relogin(lite, monkeypatch, request):
    from tests import qt_helpers

    qt_helpers.qapp(request)
    from cozone.core import cookies as CK
    from cozone.core.settings import PLATFORMS, Settings

    ld = lite
    s = Settings.load()
    _write_login("xiaohongshu", "web_session", ".xiaohongshu.com")
    CK.write_login_meta("xiaohongshu", nickname="我的小号", confirmed=True, saved_at=1_800_000_000.0)
    _write_login("douyin", "sessionid", ".douyin.com")
    CK.write_login_meta("douyin", nickname="", confirmed=False, saved_at=1_800_000_000.0)
    asked = []

    def fake_check(platform, settings=None, profile_url="", record=True, runner=None):
        asked.append((platform, profile_url))
        res = CK.LoginCheck(platform=platform, state="logged_in", nickname="我的小号", egress="直连",
                            site="www.xiaohongshu.com", detail="小红书页面：已登录")
        CK.write_login_meta(platform, check=res.to_dict())
        return res
    monkeypatch.setattr(CK, "check_login", fake_check)
    lm = ld.LoginManager(None, s)
    try:
        row = PLATFORMS.index("xiaohongshu")
        t = lm.table
        assert t.columnCount() == 6 and t.item(row, 1).text() == "✅ 已登录"
        assert t.cellWidget(row, 2).text() == "退出登录" and t.item(row, lm.COL_ACCOUNT).text() == "我的小号"
        assert t.item(PLATFORMS.index("douyin"), lm.COL_ACCOUNT).text() == "（未确认）"
        assert t.item(PLATFORMS.index("tiktok"), lm.COL_ACCOUNT).text() == ""
        assert lm._relogin_buttons["xiaohongshu"].isEnabled() and not lm._relogin_buttons["tiktok"].isEnabled()
        lm.url_edit.setText(XHS_PROFILE)
        lm._check_buttons["xiaohongshu"].click()
        assert lm.wait_idle(10)
        assert asked == [("xiaohongshu", XHS_PROFILE)]
        assert lm.check_status.text().startswith("小红书：已登录：我的小号 · 直连")
        assert t.item(row, lm.COL_CHECK).text().startswith("已登录：我的小号")
        lm._check("bilibili")                                  # another platform: the 小红书 link is not used
        assert lm.wait_idle(10) and asked[-1] == ("bilibili", "")
        # 重新登录: the login dialog opens (lite build: the cookies.txt dialog), the export stays meanwhile
        opened = []

        class _Dlg:
            def __init__(self, platform, parent=None, settings=None):
                opened.append(platform)

            def exec(self):
                return 0

            def deleteLater(self):
                pass
        monkeypatch.setattr(ld, "LoginBrowser", _Dlg)
        lm._relogin("xiaohongshu")
        assert opened == ["xiaohongshu"] and ld.is_logged_in("xiaohongshu")
    finally:
        lm.shutdown()
        lm.deleteLater()
    assert ld.check_text({"state": "guest", "at": 1_800_000_000.0}).startswith("未登录 / 游客 · ")
    assert ld.check_text({"state": "logged_in", "nickname": "x", "listed": 3, "at": 0}) == "已登录：x · 试列 3 个文件"
    assert ld.check_text(None) == "" and ld.check_text({"state": ""}) == ""


def test_logout_lifts_a_verification_hold(lite):
    """Review fix: queued tasks of a held platform still name the old cookies file until they start, so after
    退出登录 the hold must go or they would wait for a 「处理验证」 that can no longer succeed."""
    from cozone.core import cookies as CK
    from cozone.core import login_guard as LG
    from cozone.core.settings import login_cookie_file

    ld = lite
    _write_login("douyin", "sessionid", ".douyin.com")
    CK.write_login_meta("douyin", nickname="抖音小号", confirmed=True, saved_at=1.0)
    LG.hold("douyin", "滑块")
    LG.hold("xiaohongshu", "461")
    ld.logout("douyin")
    assert not login_cookie_file("douyin").exists() and CK.read_login_meta("douyin") == {}
    assert LG.held("douyin") is None and LG.held("xiaohongshu") is not None, "only this platform's hold"


def test_meta_with_a_null_nickname(lite):
    from cozone.core import cookies as CK

    CK.login_meta_file("douyin").write_text('{"nickname": null, "saved_at": 1.0}', "utf-8")
    assert CK.read_login_meta("douyin")["nickname"] == "" and CK.account_text("douyin") == "（未确认）"
    assert CK.known_nicknames() == []


def test_probe_scripts_per_platform():
    from cozone.gui import login_dialog as ld

    for p in ("xiaohongshu", "bilibili", "douyin", "x"):
        js = ld.probe_js(p, fetch=True)
        assert "__BODY__" not in js and "__FETCH__" not in js and js.strip().endswith("})()")
    assert "x/web-interface/nav" in ld.probe_js("bilibili", True) and "if (true &&" in ld.probe_js("bilibili", True)
    assert "if (false &&" in ld.probe_js("bilibili", False)
    assert "__ogMe" in ld.probe_js("xiaohongshu") and "RENDER_DATA" in ld.probe_js("douyin")
    assert ld.profile_dir("douyin").name == "douyin" and ld.profile_dir("douyin").parent.name == ld.PROFILES_DIR
