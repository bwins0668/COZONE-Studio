"""Cookie 状态 (core/cookies.py + gui/cookie_dialog.py) with synthetic Netscape files only.

* ``parse_netscape``: comments / blank / malformed lines skipped, ``#HttpOnly_`` prefix, space-separated
  fallback, non-numeric expiry = session cookie, and -- the point of the module -- values are never kept
* ``cookie_status`` per source (none / login helper / user file / browser) and per state: ok, 7 天内过期,
  已过期, 缺少关键 Cookie (primary vs. secondary names), 文件不存在, 文件无法解析
* ``need_login_hint`` texts for the main window's 需要登录 failures
* the dialog offscreen: 7 rows, colours from the palette, 选择 cookies.txt… / 退出登录 / 刷新 wiring

Isolated %APPDATA% per test (``fresh_appdata``); nothing here reads a real browser or logs in anywhere.
"""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from cozone.core import cookies as C
from cozone.core.settings import LOGIN_PLATFORMS, Settings, login_cookie_file

NOW = 1_800_000_000.0          # fixed "now" (2027-01) so the expiry maths is deterministic
DAY = 86400.0


def netscape(*rows: tuple, header: bool = True, extra: str = "") -> str:
    """Rows: (domain, name, expires[, value]) -> a Netscape cookies.txt text.  Values are dummies."""
    lines = ["# Netscape HTTP Cookie File", "# test fixture", ""] if header else []
    for r in rows:
        domain, name, exp = r[0], r[1], r[2]
        value = r[3] if len(r) > 3 else "dummy-value-" + name
        lines.append("\t".join([domain, "TRUE" if domain.startswith(".") else "FALSE", "/", "TRUE", str(int(exp)), name, value]))
    return "\n".join(lines) + ("\n" + extra if extra else "") + "\n"


def write_login(platform: str, text: str) -> Path:
    f = login_cookie_file(platform)
    f.write_text(text, "utf-8")
    return f


@pytest.fixture
def s(fresh_appdata) -> Settings:
    return Settings()


# ====================================================================== parsing
def test_parse_netscape_is_tolerant_and_keeps_no_values(og_tmp):
    f = og_tmp / "c.txt"
    f.write_text(
        "# Netscape HTTP Cookie File\n"
        "\n"
        ".x.com\tTRUE\t/\tTRUE\t1900000000\tauth_token\tSECRET-TOKEN-VALUE\n"
        "#HttpOnly_.x.com\tTRUE\t/\tTRUE\t1900000000\tct0\tSECRET-CT0\n"
        "x.com TRUE / FALSE 0 guest_id v1\n"                       # space separated (some exporters)
        ".x.com\tTRUE\t/\tTRUE\tnot-a-number\tlang\ten\n"           # bad expiry -> session cookie
        ".x.com\tTRUE\t/\tTRUE\t1900000000\tempty\t\n"              # empty value is fine
        "this line is garbage\n"
        "only\tthree\tfields\n"
        "\t\t\t\t\t\t\n",                                          # all-empty fields
        "utf-8")
    cs = C.parse_netscape(f)
    assert [(c.domain, c.name, c.expires) for c in cs] == [
        (".x.com", "auth_token", 1900000000.0), (".x.com", "ct0", 1900000000.0), ("x.com", "guest_id", 0.0),
        (".x.com", "lang", 0.0), (".x.com", "empty", 1900000000.0)]
    assert cs[0].secure is True and cs[2].secure is False
    dumped = repr(cs)
    assert "SECRET" not in dumped and not hasattr(cs[0], "value"), "cookie values must never be kept"
    (og_tmp / "empty.txt").write_text("", "utf-8")
    assert C.parse_netscape(og_tmp / "empty.txt") == []
    with pytest.raises(OSError):
        C.parse_netscape(og_tmp / "missing.txt")


def test_parse_netscape_bom_and_crlf(og_tmp):
    f = og_tmp / "bom.txt"
    f.write_bytes(b"\xef\xbb\xbf# header\r\n.weibo.com\tTRUE\t/\tTRUE\t1900000000\tSUB\tv\r\n")
    cs = C.parse_netscape(f)
    assert len(cs) == 1 and cs[0].name == "SUB" and cs[0].domain == ".weibo.com"


# ====================================================================== status per source
def test_status_none_browser_and_file_sources(s):
    st = C.cookie_status("x", s, NOW)
    assert (st.source, st.state, st.source_text, st.state_text, st.usable) == ("none", "none", "无", "未配置", False)
    assert st["state"] == "none" and st.to_dict()["state_text"] == "未配置"
    s.cookies["x"]["mode"] = "none"
    assert C.cookie_status("x", s, NOW).state == "none"
    s.cookies["x"] = {"mode": "browser", "browser": "firefox", "file": ""}
    st = C.cookie_status("x", s, NOW)
    assert (st.source, st.state, st.source_text, st.state_text, st.usable) == ("browser", "browser", "浏览器 firefox", "由浏览器提供", True)
    assert st.count == 0 and st.path == "", "the browser store is never inspected"
    # mode "file" with an empty path = nothing configured
    s.cookies["x"] = {"mode": "file", "browser": "firefox", "file": ""}
    assert C.cookie_status("x", s, NOW).state == "none"
    # all platforms with a login at once (v0.14: YouTube has none)
    assert set(C.all_cookie_status(s, NOW)) == set(LOGIN_PLATFORMS)


def test_status_login_helper_file_ok(s):
    write_login("instagram", netscape((".instagram.com", "sessionid", NOW + 400 * DAY),
                                      (".instagram.com", "ds_user_id", NOW + 365 * DAY),
                                      (".instagram.com", "csrftoken", 0), ("www.instagram.com", "mid", NOW + 10 * DAY)))
    st = C.cookie_status("instagram", s, NOW)
    assert st.source == "login" and st.source_text == "登录助手" and st.path == str(login_cookie_file("instagram"))
    assert st.state == "ok" and st.state_text == "正常" and st.color == "ok" and st.usable
    assert st.count == 4 and st.domains == ["instagram.com", "www.instagram.com"]
    assert st.key_names == ["sessionid", "ds_user_id"] and st.missing == []
    assert st.earliest_expiry == NOW + 365 * DAY and st.days_left == 365, "the earliest KEY cookie, not 'mid'"
    assert "还有 365 天" in st.expiry_text() and "SECRET" not in st.detail() and "dummy" not in st.detail()
    assert "关键 Cookie：sessionid, ds_user_id" in st.detail()
    assert C.need_login_hint("instagram", s, NOW) == ""


def test_status_soon_and_expired(s):
    write_login("bilibili", netscape((".bilibili.com", "SESSDATA", NOW + 3 * DAY), (".bilibili.com", "bili_jct", NOW + 300 * DAY)))
    st = C.cookie_status("bilibili", s, NOW)
    assert (st.state, st.state_text, st.color, st.days_left, st.usable) == ("soon", "7 天内过期", "warn", 3, True)
    assert C.need_login_hint("bilibili", s, NOW) == "（Cookie 即将过期）"
    # exactly at the boundary: 7 days is not "soon" any more, 7 days - 1 s is
    write_login("bilibili", netscape((".bilibili.com", "SESSDATA", NOW + 7 * DAY)))
    assert C.cookie_status("bilibili", s, NOW).state == "ok"
    write_login("bilibili", netscape((".bilibili.com", "SESSDATA", NOW + 7 * DAY - 1)))
    assert C.cookie_status("bilibili", s, NOW).state == "soon"
    # expired
    write_login("bilibili", netscape((".bilibili.com", "SESSDATA", NOW - 2 * DAY), (".bilibili.com", "bili_jct", NOW + 300 * DAY)))
    st = C.cookie_status("bilibili", s, NOW)
    assert (st.state, st.state_text, st.color, st.usable) == ("expired", "已过期", "error", False)
    assert st.days_left == -2 and st.expiry_text().startswith("已于 ")
    assert C.need_login_hint("bilibili", s, NOW) == "（Cookie 可能已过期）"
    # the session-cookie form (expiry 0) of a key cookie never expires
    write_login("bilibili", netscape((".bilibili.com", "SESSDATA", 0), (".bilibili.com", "bili_jct", 0)))
    st = C.cookie_status("bilibili", s, NOW)
    assert st.state == "ok" and st.earliest_expiry is None and st.expiry_text() == "会话 Cookie（不过期）"


def test_status_missing_key_primary_vs_secondary(s):
    # primary missing -> 缺少关键 Cookie even though other cookies are fine
    write_login("x", netscape((".x.com", "ct0", NOW + 300 * DAY), (".x.com", "guest_id", NOW + 300 * DAY)))
    st = C.cookie_status("x", s, NOW)
    assert (st.state, st.state_text, st.color, st.usable) == ("missing_key", "缺少关键 Cookie", "error", False)
    assert st.key_names == ["ct0"] and st.missing == ["auth_token"] and st.count == 2
    assert "缺少：auth_token" in st.detail()
    assert C.need_login_hint("x", s, NOW) == "（Cookie 文件缺少关键 Cookie）"
    # only a secondary missing -> still ok, but reported
    write_login("x", netscape((".x.com", "auth_token", NOW + 300 * DAY)))
    st = C.cookie_status("x", s, NOW)
    assert st.state == "ok" and st.missing == ["ct0"] and st.key_names == ["auth_token"]
    # weibo / douyin / tiktok / threads name tables
    write_login("weibo", netscape((".weibo.com", "SUB", NOW + 30 * DAY), (".weibo.com", "SUBP", NOW + 30 * DAY)))
    assert C.cookie_status("weibo", s, NOW).state == "ok"
    write_login("douyin", netscape((".douyin.com", "sessionid_ss", NOW + 30 * DAY)))
    assert C.cookie_status("douyin", s, NOW).state == "missing_key"
    write_login("tiktok", netscape((".tiktok.com", "sessionid", NOW + 30 * DAY)))
    assert C.cookie_status("tiktok", s, NOW).state == "ok"
    write_login("threads", netscape((".threads.net", "sessionid", NOW + 30 * DAY)))
    assert C.cookie_status("threads", s, NOW).domains == ["threads.net"]


def test_status_file_missing_empty_and_malformed(s, og_tmp):
    # user-chosen file that does not exist (cookie_spec would silently send nothing)
    s.cookies["x"] = {"mode": "file", "browser": "firefox", "file": str(og_tmp / "nope.txt")}
    st = C.cookie_status("x", s, NOW)
    assert (st.source, st.source_text, st.state, st.state_text, st.color) == ("file", "cookies.txt 文件", "no_file", "文件不存在", "error")
    assert st.path == str(og_tmp / "nope.txt") and s.cookie_spec("x") is None
    assert C.need_login_hint("x", s, NOW) == "（Cookie 文件不可用）"
    # empty file
    f = og_tmp / "empty.txt"
    f.write_text("", "utf-8")
    s.cookies["x"]["file"] = str(f)
    assert C.cookie_status("x", s, NOW).state == "no_file"
    # only comments / garbage
    f.write_text("# Netscape HTTP Cookie File\njust some text\nmore text here\n", "utf-8")
    st = C.cookie_status("x", s, NOW)
    assert (st.state, st.state_text, st.count) == ("malformed", "文件无法解析", 0)
    assert C.need_login_hint("x", s, NOW) == "（Cookie 文件不可用）"
    # garbage lines mixed with a valid one: the valid one counts
    f.write_text("garbage\n" + netscape((".x.com", "auth_token", NOW + 30 * DAY), header=False) + "more garbage\n", "utf-8")
    st = C.cookie_status("x", s, NOW)
    assert st.state == "ok" and st.count == 1
    # login helper export that is empty (0 bytes) -> cookie_spec ignores it and so do we
    write_login("weibo", "")
    assert C.cookie_status("weibo", s, NOW).state == "no_file"


def test_cookie_status_never_raises_and_uses_wall_clock_by_default(s, monkeypatch):
    write_login("x", netscape((".x.com", "auth_token", time.time() + 30 * DAY)))
    assert C.cookie_status("x", s).state == "ok"
    # an unreadable file is "no_file", a loading problem in the hint path is swallowed
    monkeypatch.setattr(C, "parse_netscape", lambda p: (_ for _ in ()).throw(OSError("locked")))
    assert C.cookie_status("x", s, NOW).state == "no_file"
    monkeypatch.setattr(C, "cookie_status", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    assert C.need_login_hint("x", s) == ""


# ====================================================================== dialog (offscreen)
@pytest.fixture(scope="module")
def app(request):
    from tests import qt_helpers

    return qt_helpers.qapp(request)


def test_cookie_dialog_offscreen(app, s, og_tmp):

    from cozone.gui import cookie_dialog as cd
    from cozone.gui.app import ui_color
    from cozone.gui.cookie_dialog import COL_ACTIONS, COL_COUNT, COL_DOMAINS, COL_EXPIRY, COL_SOURCE, COL_STATE, CookieStatusDialog

    write_login("instagram", netscape((".instagram.com", "sessionid", time.time() + 300 * DAY),
                                      (".instagram.com", "ds_user_id", time.time() + 300 * DAY)))
    write_login("bilibili", netscape((".bilibili.com", "SESSDATA", time.time() - DAY)))
    s.cookies["x"] = {"mode": "browser", "browser": "firefox", "file": ""}
    s.cookies["weibo"] = {"mode": "file", "browser": "firefox", "file": str(og_tmp / "gone.txt")}

    dlg = CookieStatusDialog(None, s)
    assert dlg.wait_idle(10), "cookie read did not finish"   # the files are read in a worker thread (v0.7.1)
    t = dlg.table
    assert t.rowCount() == len(LOGIN_PLATFORMS) and t.columnCount() == len(cd.COLUMNS)      # (v0.14: no YouTube)
    row = {p: i for i, p in enumerate(LOGIN_PLATFORMS)}
    ig, bl, x, wb, tt = (row[p] for p in ("instagram", "bilibili", "x", "weibo", "tiktok"))
    assert t.item(ig, COL_SOURCE).text() == "登录助手" and t.item(ig, COL_STATE).text() == "正常"
    assert t.item(ig, COL_COUNT).text() == "2" and t.item(ig, COL_DOMAINS).text() == "instagram.com"
    assert "还有" in t.item(ig, COL_EXPIRY).text()
    assert t.item(ig, COL_STATE).foreground().color() == ui_color("ok")
    assert t.item(bl, COL_STATE).text() == "已过期" and t.item(bl, COL_STATE).foreground().color() == ui_color("error")
    assert t.item(bl, COL_STATE).font().bold()
    assert t.item(x, COL_SOURCE).text() == "浏览器 firefox" and t.item(x, COL_STATE).text() == "由浏览器提供"
    assert t.item(x, COL_COUNT).text() == "" and t.item(x, COL_STATE).foreground().color() == ui_color("muted")
    assert t.item(wb, COL_SOURCE).text() == "cookies.txt 文件" and t.item(wb, COL_STATE).text() == "文件不存在"
    assert t.item(wb, COL_COUNT).text() == "" and t.item(wb, COL_EXPIRY).text() == ""
    assert t.item(tt, COL_SOURCE).text() == "无" and t.item(tt, COL_STATE).text() == "未配置"
    assert "dummy" not in t.item(ig, COL_STATE).toolTip() and "dummy" not in t.item(ig, COL_DOMAINS).toolTip()
    assert t.cellWidget(ig, COL_ACTIONS) is not None
    # 退出登录 only where there is something to forget
    assert dlg._logout_buttons["instagram"].isEnabled() and dlg._logout_buttons["weibo"].isEnabled()
    assert not dlg._logout_buttons["x"].isEnabled() and not dlg._logout_buttons["tiktok"].isEnabled()
    assert all(b.isEnabled() for b in dlg._pick_buttons.values())

    # 选择 cookies.txt… (the file picker's result) -> mode file, saved, table re-read
    f = og_tmp / "tiktok.txt"
    f.write_text(netscape((".tiktok.com", "sessionid", time.time() + 2 * DAY)), "utf-8")
    dlg.apply_cookie_file("tiktok", str(f))
    assert dlg.wait_idle(10)
    assert s.cookies["tiktok"] == {"mode": "file", "browser": "firefox", "file": str(f)}
    assert Settings.load().cookies["tiktok"]["mode"] == "file"
    assert t.item(tt, COL_SOURCE).text() == "cookies.txt 文件" and t.item(tt, COL_STATE).text() == "7 天内过期"
    assert t.item(tt, COL_STATE).foreground().color() == ui_color("warn")

    # 退出登录: the login helper export goes, the user's own file is kept but no longer used
    dlg.logout("instagram")
    assert dlg.wait_idle(10)
    assert not login_cookie_file("instagram").exists() and t.item(ig, COL_STATE).text() == "未配置"
    dlg.logout("tiktok")
    assert dlg.wait_idle(10)
    assert f.exists() and s.cookies["tiktok"]["mode"] == "auto" and t.item(tt, COL_SOURCE).text() == "无"
    assert Settings.load().cookies["tiktok"]["mode"] == "auto"

    # 刷新 picks up a file written behind the dialog's back
    write_login("x", netscape((".x.com", "auth_token", time.time() + 100 * DAY), (".x.com", "ct0", time.time() + 100 * DAY)))
    s.cookies["x"]["mode"] = "auto"
    dlg.btn_refresh.click()
    assert not dlg.btn_refresh.isEnabled() and dlg.wait_idle(10) and dlg.btn_refresh.isEnabled()
    assert t.item(x, COL_SOURCE).text() == "登录助手" and t.item(x, COL_STATE).text() == "正常"
    assert dlg.statuses["x"].key_names == ["auth_token", "ct0"]
    dlg.deleteLater()


def test_cookie_dialog_close_while_reading_releases_the_worker(app, s, og_tmp, monkeypatch):
    """A1-class: the cookie files are parsed in a QThread now; closing (Esc / 关闭 / ×) while the read runs
    must neither block nor destroy the running thread - shutdown() releases it and drops its result."""
    from PySide6.QtWidgets import QApplication

    from cozone.gui import cookie_dialog as cd
    from cozone.gui import qthreads as QT
    from cozone.gui.cookie_dialog import COL_SOURCE, CookieStatusDialog

    gate = {"open": False}
    real = cd.all_cookie_status

    def slow(settings):
        t0 = time.monotonic()
        while not gate["open"] and time.monotonic() - t0 < 20:
            time.sleep(0.02)
        return real(settings)

    monkeypatch.setattr(cd, "all_cookie_status", slow)
    dlg = CookieStatusDialog(None, s)
    QApplication.processEvents()
    w = dlg._worker
    assert dlg.busy and w.parent() is None and dlg.table.item(0, COL_SOURCE) is None
    t0 = time.monotonic()
    dlg.reject()                                             # Esc
    assert time.monotonic() - t0 < 0.5 and dlg._shut and dlg._worker is None and QT.orphans() == 1
    gate["open"] = True
    deadline = time.monotonic() + 10
    while QT.orphans() and time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.01)
    QApplication.processEvents()
    assert QT.orphans() == 0, "the released worker finished and was dropped"
    try:
        assert not w.isRunning()
    except RuntimeError:
        pass                                                 # already deleteLater()'d: finished for sure
    assert dlg.table.item(0, COL_SOURCE) is None, "a result after shutdown is dropped"
    dlg.accept()                                             # second path: no-op
    dlg.deleteLater()


# ====================================================================== audit2 (docs/audit2/core.md) regressions
def test_k1_expiry_out_of_range_never_raises(s, og_tmp):
    """K1: a millisecond / huge / negative / NaN expiry used to be taken literally -> state ok and
    ``expiry_text()`` / ``detail()`` / ``to_dict()`` raising OSError (the cookie dialog then broke)."""
    ms_past = int((NOW - 30 * DAY) * 1000)                    # expired a month ago, written in milliseconds
    ms_future = int((NOW + 100 * DAY) * 1000)
    f = og_tmp / "ms.txt"
    f.write_text(netscape((".tiktok.com", "sessionid", ms_past)), "utf-8")
    cs = C.parse_netscape(f)
    assert cs[0].expires == pytest.approx(NOW - 30 * DAY, abs=1)
    s.cookies["tiktok"] = {"mode": "file", "browser": "firefox", "file": str(f)}
    st = C.cookie_status("tiktok", s, NOW)
    assert st.state == "expired" and st.days_left == -30 and st.expiry_text().startswith("已于 ")
    assert "到期：已于" in st.detail() and st.to_dict()["expiry_text"].startswith("已于 ")
    assert C.need_login_hint("tiktok", s, NOW) == "（Cookie 可能已过期）"
    f.write_text(netscape((".tiktok.com", "sessionid", ms_future)), "utf-8")
    st = C.cookie_status("tiktok", s, NOW)
    assert st.state == "ok" and st.days_left == 100 and "还有 100 天" in st.expiry_text()
    # beyond 2100, negative, non-finite: session cookie (like a non-numeric expiry), never an exception
    for raw in ("9999999999", "-1", "-5000000000", "nan", "inf", "-inf", "1e400"):
        assert C.normalize_expiry(raw) == 0.0, raw
    assert C.normalize_expiry(None) == 0.0 and C.normalize_expiry("") == 0.0
    assert C.normalize_expiry(" 1900000000 ") == 1900000000.0
    f.write_text("\n".join(f".tiktok.com\tTRUE\t/\tTRUE\t{raw}\tsessionid\tv" for raw in ("9999999999", "-1", "nan")) + "\n",
                 "utf-8")
    st = C.cookie_status("tiktok", s, NOW)
    assert st.state == "ok" and st.earliest_expiry is None and st.count == 3
    assert st.expiry_text() == "会话 Cookie（不过期）"
    for fn in ("expiry_text", "detail", "to_dict"):
        getattr(st, fn)()
    # defence in depth: a status built by hand with an impossible timestamp still renders
    bad = C.CookieStatus(platform="x", source="file", state="ok", key_names=["auth_token"], earliest_expiry=1e15, days_left=5)
    assert bad.expiry_text() == "到期时间无效" and "到期：到期时间无效" in bad.detail() and bad.to_dict()["expiry_text"]


def test_k2_key_cookies_must_belong_to_the_platform_domain(s, og_tmp):
    """K2: a merged export with ``.douyin.com sessionid`` made TikTok look logged in."""
    f = og_tmp / "merged.txt"
    f.write_text(netscape((".douyin.com", "sessionid", NOW + 30 * DAY), (".tiktok.com", "tt_csrf", NOW + 30 * DAY),
                          (".x.com", "auth_token", NOW + 30 * DAY), (".twitter.com", "ct0", NOW + 30 * DAY),
                          (".instagram.com.evil.example", "sessionid", NOW + 30 * DAY),
                          ("notinstagram.com", "ds_user_id", NOW + 30 * DAY)), "utf-8")
    for p in ("tiktok", "douyin", "x", "instagram", "threads"):
        s.cookies[p] = {"mode": "file", "browser": "firefox", "file": str(f)}
    tt = C.cookie_status("tiktok", s, NOW)
    assert tt.state == "missing_key" and tt.key_names == [] and tt.missing == ["sessionid"] and tt.count == 6
    assert C.need_login_hint("tiktok", s, NOW) == "（Cookie 文件缺少关键 Cookie）"
    assert C.cookie_status("douyin", s, NOW).state == "ok"
    x = C.cookie_status("x", s, NOW)
    assert x.state == "ok" and x.key_names == ["auth_token", "ct0"], "x.com and twitter.com both count"
    ig = C.cookie_status("instagram", s, NOW)
    assert ig.state == "missing_key" and ig.key_names == [], "suffix match, not substring"
    assert C.cookie_status("threads", s, NOW).state == "missing_key"
    # the login helper's own exports (www. / sub-domains) keep working
    write_login("instagram", netscape(("www.instagram.com", "sessionid", NOW + 30 * DAY),
                                      (".instagram.com", "ds_user_id", NOW + 30 * DAY)))
    s.cookies["instagram"] = {"mode": "auto", "browser": "firefox", "file": ""}
    assert C.cookie_status("instagram", s, NOW).state == "ok"
    write_login("threads", netscape((".instagram.com", "sessionid", NOW + 30 * DAY)))
    s.cookies["threads"] = {"mode": "auto", "browser": "firefox", "file": ""}
    assert C.cookie_status("threads", s, NOW).state == "ok", "Threads accepts the Instagram session"
    assert C.domain_matches(".www.x.com", ("x.com",)) and C.domain_matches("X.COM.", ("x.com",))
    assert not C.domain_matches("x.com.evil", ("x.com",)) and not C.domain_matches("notx.com", ("x.com",))
    assert C.domain_matches("anything", ()) and set(C.SESSION_DOMAINS) == set(C.SESSION_COOKIES)


def test_k3_hint_for_unconfigured_and_browser_sources(s):
    """K3: the two most common causes of 需要登录 had no hint at all."""
    assert C.need_login_hint("x", s, NOW) == "（未配置登录 Cookie）"
    s.cookies["x"] = {"mode": "none", "browser": "firefox", "file": ""}
    assert C.need_login_hint("x", s, NOW) == "（未配置登录 Cookie）"
    s.cookies["x"] = {"mode": "browser", "browser": "chrome", "file": ""}
    hint = C.need_login_hint("x", s, NOW)
    assert hint.startswith("（") and "浏览器" in hint and "cookies.txt" in hint
    write_login("x", netscape((".x.com", "auth_token", NOW + 30 * DAY)))
    s.cookies["x"]["mode"] = "auto"
    assert C.need_login_hint("x", s, NOW) == "", "cookies that look fine give no clue"


# ====================================================================== 登录管理 (login_dialog.cookie_status, v0.10)
def test_login_manager_status_follows_the_saved_logins_expiry(s):
    """登录管理 used to show ✅ 已登录 for any saved file holding the session cookie's name, even an expired one."""
    from cozone.gui import login_dialog as ld

    now = time.time()                    # the dialog asks core.cookies with the wall clock
    write_login("douyin", netscape((".douyin.com", "sessionid", now + 100 * DAY)))
    assert ld.cookie_status("douyin", s) == "✅ 已登录"
    write_login("douyin", netscape((".douyin.com", "sessionid", now + 3 * DAY)))
    assert ld.cookie_status("douyin", s) == "✅ 已登录（7 天内过期）"
    write_login("douyin", netscape((".douyin.com", "sessionid", now - DAY)))
    assert ld.cookie_status("douyin", s) == "⚠️ 登录已过期"
    # a session cookie (expiry 0, as the login helper saves those) has no date to go by; rednote.com counts
    write_login("xiaohongshu", netscape((".rednote.com", "web_session", 0)))
    assert ld.cookie_status("xiaohongshu", s) == "✅ 已登录"
    assert ld.cookie_status("tiktok", s) == "未登录"
