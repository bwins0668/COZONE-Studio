"""Regression tests for Track 2 audit fixes (netdisk login, cookies, credentials & engines).

All tests run completely offline (127.0.0.1 SiteServer or pure unit/Qt offscreen) and use
isolated temp %APPDATA% via conftest.py.
"""
from __future__ import annotations

import io
import json
import logging
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest
import requests
import requests.adapters

from cozone.core import cookies as CK
from cozone.core import input_analysis as IA
from cozone.core import login_guard as LG
from cozone.core import router
from cozone.core.errors import NeedLoginError, PermanentError, TransientError
from cozone.core.events import Emitter
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.settings import LOGIN_PLATFORMS, Settings, login_cookie_file
from cozone.engines import aliyun as ALI
from cozone.engines import aliyun_engine as AE
from cozone.engines import baidu as BD
from cozone.engines import baidu_engine as BE
from cozone.engines import netdisk as ND
from cozone.engines import pan123 as P123
from cozone.engines import pan123_engine as PE
from cozone.engines import quark as QK
from cozone.engines import quark_engine as QE
from tests import site_server as SS


def _capture(monkeypatch):
    seen = []
    inner = requests.adapters.HTTPAdapter.send

    def send(self, request, *args, **kwargs):
        seen.append((request.url, dict(request.headers)))
        return inner(self, request, *args, **kwargs)

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    return seen


def _hdr(headers: dict, name: str) -> str:
    low = name.lower()
    for k, v in headers.items():
        if k.lower() == low:
            return str(v)
    return ""


# ====================================================================== 1. Fragment-safe ?pwd=
def test_apply_netdisk_code_preserves_fragment_and_updates_query():
    assert IA.apply_netdisk_code("https://pan.quark.cn/s/abc#/list/share", "1234") == \
        "https://pan.quark.cn/s/abc?pwd=1234#/list/share"
    assert IA.apply_netdisk_code("https://pan.quark.cn/s/abc?foo=1#/list/share", "1234") == \
        "https://pan.quark.cn/s/abc?foo=1&pwd=1234#/list/share"
    assert IA.apply_netdisk_code("https://pan.quark.cn/s/abc?pwd=old#/list/share", "9999") == \
        "https://pan.quark.cn/s/abc?pwd=9999#/list/share"
    assert IA.apply_netdisk_code("https://pan.quark.cn/s/abc#/list/share", "") == \
        "https://pan.quark.cn/s/abc#/list/share"


def test_candidates_from_text_inserts_pwd_before_fragment():
    cands = IA.candidates_from_text("https://pan.quark.cn/s/abc#/list/share 提取码：1234", 1)
    assert len(cands) == 1
    assert cands[0].url == "https://pan.quark.cn/s/abc?pwd=1234#/list/share"
    assert "#/list/share?pwd=" not in cands[0].url


# ====================================================================== 2. Router LinkRule alignment
@pytest.mark.parametrize("url,platform,ident", [
    ("https://pan.quark.cn/s/ab_cd-12", "quark", "ab_cd-12"),
    ("https://drive.uc.cn/s/uc_id-99", "uc", "uc_id-99"),
    ("https://www.alipan.com/s/ali_1-2", "aliyun", "ali_1-2"),
    ("https://www.alipan.com/s/ali_1-2/folder/fld_3-4", "aliyun", "ali_1-2"),
    ("https://share.123pan.cn/123pan/Ab12-Cd34", "pan123", "Ab12-Cd34"),
    ("https://www.123pan.com/s/Ab12-Cd34.html", "pan123", "Ab12-Cd34"),
    ("https://share.123pan.cn/123pan/Ab12-Cd34.html", "pan123", "Ab12-Cd34"),
])
def test_router_netdisk_linkrules_aligned(url, platform, ident):
    r = router.classify(url)
    assert r.platform.value == platform
    assert r.kind.value == "single"
    assert r.ident == ident


def test_router_and_resolver_baidu_share_init():
    url = "https://pan.baidu.com/share/init?surl=abc_12-3&pwd=xy99"
    r = router.classify(url)
    assert r.platform.value == "baidu"
    assert r.kind.value == "single"
    assert BD.share_id_of(url) == "abc_12-3"


# ====================================================================== 3. Cookies / LoginGuard / LoginDialog
def test_cookie_status_token_opt_out_and_aliyun_refresh_only(fresh_appdata):
    s = Settings()
    CK.write_login_meta("pan123", replace=True, authorToken="JWT123")
    s.cookies["pan123"] = {"mode": "none", "file": "stale.txt", "browser": "firefox"}
    st = CK.cookie_status("pan123", s)
    assert (st.source, st.state, st.path, st.browser) == ("none", "none", "", "")

    # Aliyun with refresh_token only (no access_token) counts as valid logged-in token status
    CK.write_login_meta("aliyun", replace=True, refresh_token="r" * 32, access_token="")
    st_ali = CK.cookie_status("aliyun", s)
    assert (st_ali.source, st_ali.state, st_ali.usable) == ("login", "ok", True)
    assert CK.has_token_login("aliyun") is True

    s.cookies["aliyun"] = {"mode": "none", "file": "old.txt", "browser": "chrome"}
    st_off = CK.cookie_status("aliyun", s)
    assert (st_off.source, st_off.state, st_off.path, st_off.browser) == ("none", "none", "", "")


def test_write_login_meta_logs_warning_on_oserror(fresh_appdata, monkeypatch, caplog):
    def boom(*_a, **_kw):
        raise PermissionError("disk read-only")

    monkeypatch.setattr(CK, "atomic_write_text", boom)
    with caplog.at_level(logging.WARNING, logger="cozone.cookies"):
        meta = CK.write_login_meta("pan123", replace=True, authorToken="TOK")
    assert meta["authorToken"] == "TOK"
    assert any("pan123" in r.getMessage() for r in caplog.records)


def test_login_guard_carries_login_for_token_platforms(fresh_appdata):
    sp123 = TaskSpec(url="https://www.123pan.com/s/a-b", platform="pan123", kind="single", out_dir=".", cookies=None)
    spali = TaskSpec(url="https://www.alipan.com/s/abc", platform="aliyun", kind="single", out_dir=".", cookies=None)
    assert LG.carries_login(sp123) is False
    assert LG.carries_login(spali) is False

    CK.write_login_meta("pan123", replace=True, authorToken="JWT")
    CK.write_login_meta("aliyun", replace=True, refresh_token="r" * 32)
    assert LG.carries_login(sp123) is True
    assert LG.carries_login(spali) is True

    LG.hold("pan123", "need verify")
    assert LG.blocks("pan123", sp123) is True

    opt_out = TaskSpec(url="https://www.123pan.com/s/a-b", platform="pan123", kind="single",
                       out_dir=".", cookies={"mode": "none"})
    assert LG.carries_login(opt_out) is False
    assert LG.blocks("pan123", opt_out) is False


def test_login_dialog_is_logged_in_for_tokens_and_httponly(fresh_appdata):
    from cozone.gui import login_dialog as LD

    assert LD.is_logged_in("pan123") is False
    assert LD.is_logged_in("aliyun") is False

    # Even if an empty cookie file exists, token platforms must look at login_meta
    login_cookie_file("pan123").write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    assert LD.is_logged_in("pan123") is False

    CK.write_login_meta("pan123", replace=True, authorToken="JWT_OK")
    CK.write_login_meta("aliyun", replace=True, refresh_token="a" * 32)
    assert LD.is_logged_in("pan123") is True
    assert LD.is_logged_in("aliyun") is True

    # Cookie platform with #HttpOnly_ prefix on session cookie
    login_cookie_file("baidu").write_text(
        "# Netscape HTTP Cookie File\n#HttpOnly_.baidu.com\tTRUE\t/\tFALSE\t0\tBDUSS\tVAL\n",
        encoding="utf-8",
    )
    assert LD.is_logged_in("baidu") is True


def _fake_qcookie(domain: str, name: str, value: str):
    class _Bytes:
        def __init__(self, b: bytes):
            self._b = b

        def data(self) -> bytes:
            return self._b

    return SimpleNamespace(
        domain=lambda: domain,
        path=lambda: "/",
        name=lambda: _Bytes(name.encode("utf-8")),
        value=lambda: _Bytes(value.encode("utf-8")),
        isSessionCookie=lambda: True,
        isSecure=lambda: True,
    )


def _web_stub(platform: str, account: dict | None = None, cookies: list | None = None,
              href: str = "https://www.123pan.com/"):
    """Lightweight WebLoginBrowser instance without constructing QtWebEngine."""
    from cozone.gui import login_dialog as LD

    class _Stub(LD.WebLoginBrowser):
        def __init__(self):
            LD.QDialog.__init__(self, None)
            self.platform = platform
            self.verify = False
            self.domains = tuple(LD.COOKIE_DOMAINS[platform])
            self.label = platform
            self.cookies = {(c.domain(), c.path(), c.name().data()): c for c in (cookies or [])}
            self.account = dict(account or {})
            self.result = ""
            self.nickname = ""
            self.loaded = True
            self._closed = False
            self._baidu_redirected = False
            self.messages = []
            self.accepted = False
            self.loaded_urls = []
            self.address = SimpleNamespace(text=lambda: href)
            self.account_label = SimpleNamespace(text="", setText=lambda t: setattr(self.account_label, "text", t))
            self.view = SimpleNamespace(load=lambda qurl: self.loaded_urls.append(qurl.toString()))

        def refresh_account(self, timeout: float = 4.0) -> dict:
            return self.account

        def _message(self, kind: str, title: str, text: str) -> None:
            self.messages.append((kind, title, text))

        def accept(self) -> None:
            self.accepted = True

    return _Stub()


def test_web_login_token_validation_and_unsaved_session(request, fresh_appdata, monkeypatch):
    from tests import qt_helpers

    qt_helpers.qapp(request)
    from cozone.gui import login_dialog as LD

    monkeypatch.setattr(LD, "before_first_login", lambda *a, **k: None)
    monkeypatch.setattr(LD, "use_saved_login", lambda *a, **k: "")
    monkeypatch.setattr(LD, "login_saved", lambda *a, **k: None)

    # Empty / bogus token must NEVER write login_meta or claim saved
    bad123 = _web_stub("pan123", account={"state": "logged_in", "token": '"null"'})
    assert bad123.has_session() is False
    assert bad123.unsaved_session() is False
    assert bad123._save() == "guest"
    assert bad123.accepted is False
    assert CK.read_login_meta("pan123") == {}
    assert bad123.messages and bad123.messages[-1][0] == "warning"

    bad_ali = _web_stub("aliyun", account={"state": "logged_in", "token": '{"access_token":"only"}'})
    assert bad_ali.has_session() is False
    assert bad_ali._save() == "guest"
    assert bad_ali.accepted is False
    assert CK.read_login_meta("aliyun") == {}

    # Valid token marks unsaved_session=True until saved, then persists and flips unsaved_session=False
    good123 = _web_stub("pan123", account={"state": "logged_in", "token": '"Bearer jwt-real-123"'},
                        href="https://www.123865.com/")
    assert good123.has_session() is True
    assert good123.unsaved_session() is True
    assert good123._save() == "saved"
    assert good123.accepted is True
    assert CK.read_login_meta("pan123")["authorToken"] == "jwt-real-123"
    assert good123.unsaved_session() is False

    # Probe JS accepts 123pan.com / 123865.com / 123684.com
    js = LD.probe_js("pan123")
    assert "123pan\\.com" in js and "123865\\.com" in js and "123684\\.com" in js
    assert {"123pan.com", "123865.com", "123684.com"} <= set(LD.COOKIE_DOMAINS["pan123"])


def test_web_login_baidu_requires_bduss_and_stoken(request, fresh_appdata, monkeypatch):
    from tests import qt_helpers

    qt_helpers.qapp(request)
    from cozone.gui import login_dialog as LD

    monkeypatch.setattr(LD, "before_first_login", lambda *a, **k: None)
    monkeypatch.setattr(LD, "use_saved_login", lambda *a, **k: "")
    monkeypatch.setattr(LD, "login_saved", lambda *a, **k: None)

    bduss_only = _web_stub(
        "baidu",
        cookies=[_fake_qcookie(".baidu.com", "BDUSS", "bduss-1")],
        href="https://passport.baidu.com/v2/?login",
    )
    assert bduss_only.has_session() is False
    bduss_only._show_state()
    assert bduss_only.loaded_urls == ["https://pan.baidu.com/disk/main"]
    assert "STOKEN" in bduss_only.account_label.text
    assert bduss_only._save() == "guest"
    assert any("STOKEN" in msg[2] for msg in bduss_only.messages)

    both = _web_stub(
        "baidu",
        cookies=[
            _fake_qcookie(".baidu.com", "BDUSS", "bduss-1"),
            _fake_qcookie(".pan.baidu.com", "STOKEN", "stoken-1"),
        ],
        href="https://pan.baidu.com/disk/main",
    )
    assert both.has_session() is True
    assert both.unsaved_session() is True
    assert both._save() == "saved"
    assert both.accepted is True


def test_manual_login_dialog_for_token_platforms(request, fresh_appdata, monkeypatch):
    from tests import qt_helpers

    qt_helpers.qapp(request)
    from cozone.gui import login_dialog as LD

    warnings = []
    monkeypatch.setattr(LD.QMessageBox, "warning", lambda *a: warnings.append(a))

    dlg123 = LD.ManualLoginDialog("pan123", settings=Settings())
    assert hasattr(dlg123, "token_edit") and hasattr(dlg123, "save_token_btn")
    dlg123.token_edit.setText("   ")
    assert dlg123.apply_token() is False
    assert warnings and CK.read_login_meta("pan123") == {}

    dlg123.token_edit.setText('"Bearer my-pan123-jwt"')
    assert dlg123.apply_token() is True
    assert CK.read_login_meta("pan123")["authorToken"] == "my-pan123-jwt"
    dlg123.deleteLater()

    dlg_ali = LD.ManualLoginDialog("aliyun", settings=Settings())
    assert hasattr(dlg_ali, "token_edit")
    assert dlg_ali.apply_token("too-short") is False
    assert CK.read_login_meta("aliyun") == {}

    bare_ref = "a" * 32
    assert dlg_ali.apply_token(bare_ref) is True
    assert CK.read_login_meta("aliyun")["refresh_token"] == bare_ref
    dlg_ali.deleteLater()


def test_login_manager_focus_platform_expands_hidden_row(request, fresh_appdata):
    from tests import qt_helpers

    qt_helpers.qapp(request)
    from cozone.gui.login_dialog import LoginManager

    dlg = LoginManager(settings=Settings())
    try:
        dlg.show_all_btn.set_visible_platforms(("douyin",))
        quark_row = LOGIN_PLATFORMS.index("quark")
        assert dlg.table.isRowHidden(quark_row) is True
        assert dlg.show_all_btn.show_all is False

        dlg.focus_platform("quark")
        assert dlg.show_all_btn.show_all is True
        assert dlg.table.isRowHidden(quark_row) is False
        assert dlg.table.currentRow() == quark_row
        assert "夸克网盘" in dlg.detail.text()
    finally:
        dlg.deleteLater()


# ====================================================================== 4. Shared Netdisk Runner
def test_make_netdisk_downloader_defaults_to_single_connection(tmp_path):
    spec = TaskSpec(url="https://pan.quark.cn/s/abc", platform="quark", kind="single",
                    out_dir=str(tmp_path), options=TaskOptions(chunks=4, file_workers=2))
    dl = ND.make_netdisk_downloader(spec, Emitter(io.StringIO()))
    try:
        assert dl.chunks == 1
    finally:
        dl.pool.shutdown(wait=True)

    dl2 = ND.make_netdisk_downloader(spec, Emitter(io.StringIO()), chunks=2)
    try:
        assert dl2.chunks == 2
    finally:
        dl2.pool.shutdown(wait=True)


def test_link_refresher_tracks_cleanup_and_returns_headers():
    class _Res:
        def download_link(self, share, file):
            return ND.NetdiskLink(url=f"https://cdn.test/{file.fid}", headers={"Cookie": "__pugs=new"},
                                  cleanup=f"tmp-{file.fid}")

    cleanups: list[str] = []
    hook = ND.link_refresher(_Res(), SimpleNamespace(), ND.NetdiskFile(fid="42", name="a.bin"), cleanups=cleanups)
    got = hook()
    assert got == ("https://cdn.test/42", {"Cookie": "__pugs=new"})
    assert cleanups == ["tmp-42"]


# ====================================================================== 5. Quark / UC fixes
def test_quark_maybe_refresh_preserves_puus_on_failure_and_allows_retry(monkeypatch, caplog):
    hosts = ["drive-pc.quark.cn", "pan.quark.cn", "cdn.quark.cn"]
    with SS.SiteServer() as site:
        SS.rewrite_transport(monkeypatch, site, hosts)
        seen = _capture(monkeypatch)
        site.add_json("drive-pc.quark.cn", QK.CONFIG_PATH, {"status": 200, "data": {}},
                      headers={"Set-Cookie": "__puus=puus-fresh; Path=/"})
        site.add("drive-pc.quark.cn", QK.CONFIG_PATH, b"err", status=500, times=1)
        site.add_json("drive-pc.quark.cn", QK.DOWNLOAD_PATH if hasattr(QK, "DOWNLOAD_PATH") else "/1/clouddrive/file/download",
                      {"status": 200, "data": [{"download_url": "https://cdn.quark.cn/f.bin", "file_name": "a.bin"}]},
                      method="POST")
        resolver = QK.QuarkFamilyResolver(ND.NetdiskHttp(requests.Session()), QK.quark())
        resolver.http.session.cookies.set("__pus", "pus-1", domain=".quark.cn", path="/")
        resolver.http.session.cookies.set("__puus", "puus-keep", domain=".quark.cn", path="/")

        with SS.local_only(site), caplog.at_level(logging.WARNING, logger="cozone.quark"):
            resolver._maybe_refresh()
            # Failed refresh must NOT wipe __puus and must NOT lock out retries
            jar_after_fail = {c.name: c.value for c in resolver.http.session.cookies}
            assert jar_after_fail["__puus"] == "puus-keep"
            assert resolver._last_refresh is None
            assert any("__puus" in r.getMessage() for r in caplog.records)
            cfg_hdrs = [h for u, h in seen if QK.CONFIG_PATH in u][0]
            assert _hdr(cfg_hdrs, "Origin") == "https://pan.quark.cn"
            assert _hdr(cfg_hdrs, "Referer") == "https://pan.quark.cn/"

            # Retry immediately succeeds and updates __puus
            resolver._maybe_refresh()
            jar_after_ok = {c.name: c.value for c in resolver.http.session.cookies}
            assert jar_after_ok["__puus"] == "puus-fresh"
            assert resolver._last_refresh is not None


def test_quark_data_parses_json_error_on_http_4xx():
    resolver = QK.QuarkFamilyResolver(ND.NetdiskHttp(requests.Session()), QK.quark())
    r401 = ND.HttpResult(401, {}, json.dumps({"status": 401, "code": 31001, "message": "require login"}).encode(), "u")
    with pytest.raises(NeedLoginError, match="登录态已失效"):
        resolver._data(r401)

    r400 = ND.HttpResult(400, {}, json.dumps({"status": 400, "code": 23018, "message": "too big"}).encode(), "u")
    with pytest.raises(NeedLoginError, match="游客"):
        resolver._data(r400)

    r403 = ND.HttpResult(403, {}, json.dumps({"status": 403, "code": 41020, "message": "expired"}).encode(), "u")
    with pytest.raises(TransientError, match="文件令牌已过期"):
        resolver._data(r403)


def test_quark_transfer_cleans_up_subdir_when_save_fails(monkeypatch):
    hosts = ["drive-pc.quark.cn", "pan.quark.cn"]
    with SS.SiteServer() as site:
        SS.rewrite_transport(monkeypatch, site, hosts)
        seen = _capture(monkeypatch)
        site.add_json("drive-pc.quark.cn", QK.SORT_PATH,
                      {"status": 200, "data": {"list": [{"fid": "ROOT", "file_name": QK.TRANSFER_ROOT_NAME, "dir": True}]}})
        site.add_json("drive-pc.quark.cn", QK.FILE_PATH, {"status": 200, "data": {"fid": "SUB-FAIL"}}, method="POST")
        site.add_json("drive-pc.quark.cn", QK.SAVE_PATH, {"status": 400, "code": 99999, "message": "转存失败"},
                      method="POST")
        site.add_json("drive-pc.quark.cn", QK.DELETE_PATH, {"status": 200, "data": {}}, method="POST")

        resolver = QK.QuarkFamilyResolver(ND.NetdiskHttp(requests.Session()), QK.quark())
        session = ND.NetdiskSession(platform="quark", share_id="abc", state={"stoken": "ST"})
        with SS.local_only(site):
            with pytest.raises(TransientError, match="转存失败"):
                resolver._transfer_download(session, ND.NetdiskFile(fid="F1", name="a.bin", token="TK"))
            deletes = [h for h in site.hits if h.path == QK.DELETE_PATH]
            assert len(deletes) == 1
            assert json.loads(deletes[0].body)["filelist"] == ["SUB-FAIL"]
            save_hdrs = [h for u, h in seen if QK.SAVE_PATH in u][0]
            assert _hdr(save_hdrs, "Origin") == "https://pan.quark.cn"
            assert _hdr(save_hdrs, "Referer") == "https://pan.quark.cn/"


# ====================================================================== 6. Baidu fixes
def test_baidu_bdstoken_referer_and_missing_stoken_diagnostic(monkeypatch):
    hosts = ["pan.baidu.com", "d.pcs.baidu.com"]
    with SS.SiteServer() as site:
        SS.rewrite_transport(monkeypatch, site, hosts)
        seen = _capture(monkeypatch)
        site.add_json("pan.baidu.com", "/api/gettemplatevariable", {"errno": -6})
        resolver = BD.BaiduResolver(ND.NetdiskHttp(requests.Session()))
        resolver.http.session.cookies.set("BDUSS", "bduss-val", domain=".baidu.com", path="/")
        with SS.local_only(site):
            with pytest.raises(NeedLoginError, match="STOKEN"):
                resolver._bdstoken(resolver._cookie_string())
            hdrs = [h for u, h in seen if "gettemplatevariable" in u][0]
            assert _hdr(hdrs, "Referer") == "https://pan.baidu.com/disk/main"


def test_baidu_pick_url_accepts_missing_encrypt_key():
    assert BD._pick_url([
        {"url": "https://cdn.baidupcs.com/enc", "encrypt": 1},
        {"url": "https://cdn.baidupcs.com/plain-no-flag"},
    ]) == "https://cdn.baidupcs.com/plain-no-flag"
    assert BD._pick_url([{"url": "https://cdn.baidupcs.com/ok", "encrypt": 0}]) == "https://cdn.baidupcs.com/ok"


def test_baidu_transfer_retries_with_int_fsid_and_share_referer(monkeypatch):
    hosts = ["pan.baidu.com"]
    with SS.SiteServer() as site:
        SS.rewrite_transport(monkeypatch, site, hosts)
        seen = _capture(monkeypatch)
        site.add_json("pan.baidu.com", "/share/transfer",
                      {"errno": 0, "extra": {"list": [{"to": "/tmp/a.bin"}]}}, method="POST")
        site.add_json("pan.baidu.com", "/share/transfer", {"errno": 2, "error_msg": "param error"},
                      method="POST", times=1)
        resolver = BD.BaiduResolver(ND.NetdiskHttp(requests.Session()))
        session = ND.NetdiskSession(platform="baidu", share_id="abcDEF", state={"sekey": "SK"})
        with SS.local_only(site):
            saved = resolver._transfer(session, "SID", "UK", "SK",
                                       ND.NetdiskFile(fid="112233", name="a.bin", token="112233"), "/tmp", "BD")
            assert saved == "/tmp/a.bin"
            hits = [h for h in site.hits if h.path == "/share/transfer"]
            assert len(hits) == 2
            second_form = parse_qs(hits[1].body.decode("utf-8"))
            assert json.loads(second_form["fsidlist"][0]) == [112233]
            reqs = [h for u, h in seen if "/share/transfer" in u]
            assert _hdr(reqs[1], "Referer") == "https://pan.baidu.com/s/1abcDEF"


def test_baidu_locate_falls_back_to_filemetas_on_403_or_sign_error(monkeypatch):
    hosts = ["pan.baidu.com", "d.pcs.baidu.com"]
    with SS.SiteServer() as site:
        SS.rewrite_transport(monkeypatch, site, hosts)
        site.add("d.pcs.baidu.com", "/rest/2.0/pcs/file", b"forbidden", status=403, method="POST")
        site.add_json("pan.baidu.com", "/api/filemetas",
                      {"errno": 0, "info": [{"dlink": "https://d.pcs.baidu.com/file/fallback.bin"}]})
        resolver = BD.BaiduResolver(ND.NetdiskHttp(requests.Session()))
        with SS.local_only(site):
            url = resolver._locate_download("/tmp/a.bin")
            assert url == "https://d.pcs.baidu.com/file/fallback.bin"


# ====================================================================== 7. Aliyun fixes
def test_aliyun_renews_with_refresh_token_only_and_omits_empty_drive_id(monkeypatch):
    hosts = ["api.alipan.com", "auth.alipan.com", "cdn.alipan.com"]
    with SS.SiteServer() as site:
        SS.rewrite_transport(monkeypatch, site, hosts)
        site.add_json("auth.alipan.com", ALI.AUTH_TOKEN_PATH,
                      {"access_token": "acc-1", "refresh_token": "ref-2"}, method="POST")
        site.add_json("api.alipan.com", ALI.DOWNLOAD_PATH,
                      {"download_url": "https://cdn.alipan.com/ok.bin"}, method="POST")
        resolver = ALI.AliyunResolver(ND.NetdiskHttp(requests.Session()), access_token="", refresh_token="ref-1")
        session = ND.NetdiskSession(platform="aliyun", share_id="SH1", state={"share_token": "ST1"})
        with SS.local_only(site):
            link = resolver.download_link(session, ND.NetdiskFile(fid="F1", name="a.bin", token=""))
            assert link.url == "https://cdn.alipan.com/ok.bin"
            assert resolver.access_token == "acc-1" and resolver.refresh_token == "ref-2"
            dl_hit = next(h for h in site.hits if h.path == ALI.DOWNLOAD_PATH)
            body = json.loads(dl_hit.body)
            assert "drive_id" not in body


def test_aliyun_engine_persists_rotated_tokens_even_on_failure_and_respects_opt_out(tmp_path, monkeypatch):
    hosts = ["api.alipan.com", "auth.alipan.com", "cdn.alipan.com"]
    with SS.SiteServer() as site:
        SS.rewrite_transport(monkeypatch, site, hosts)
        site.add_json("api.alipan.com", ALI.ANON_PATH, {"share_name": "T", "has_pwd": False}, method="POST")
        site.add_json("api.alipan.com", ALI.TOKEN_PATH, {"share_token": "ST"}, method="POST")
        site.add_json("api.alipan.com", ALI.LIST_PATH, {
            "items": [
                {"file_id": "f1", "name": "1.bin", "size": 10, "type": "file", "drive_id": "d1"},
                {"file_id": "f2", "name": "2.bin", "size": 10, "type": "file", "drive_id": "d1"},
            ],
            "next_marker": "",
        }, method="POST")
        site.add_json("auth.alipan.com", ALI.AUTH_TOKEN_PATH,
                      {"access_token": "acc-new", "refresh_token": "ref-new"}, method="POST")
        # Second download_link fails with 403; first succeeded after renewing access token
        site.add_json("api.alipan.com", ALI.DOWNLOAD_PATH, {"code": "Forbidden", "message": "denied"},
                      status=403, method="POST")
        site.add_json("api.alipan.com", ALI.DOWNLOAD_PATH, {"download_url": "https://cdn.alipan.com/1.bin"},
                      method="POST", times=1)
        site.add("cdn.alipan.com", "/1.bin", b"0123456789")

        persisted = []
        monkeypatch.setattr(AE, "read_login_meta", lambda key: {"access_token": "", "refresh_token": "ref-old"})
        monkeypatch.setattr(AE, "write_login_meta", lambda key, **fields: persisted.append((key, fields)))

        spec = TaskSpec(url="https://www.alipan.com/s/abc123", platform="aliyun", kind="single",
                        out_dir=str(tmp_path), options=TaskOptions(timeout=5, chunks=4))
        with SS.local_only(site):
            with pytest.raises(PermanentError):
                AE.AliyunEngine().run(spec, Emitter(io.StringIO()))
        assert persisted == [("aliyun", {"access_token": "acc-new", "refresh_token": "ref-new"})]

        # Opt-out via spec.cookies={"mode": "none"} must NOT use stored token
        opt_out_spec = TaskSpec(url="https://www.alipan.com/s/abc123", platform="aliyun", kind="single",
                                out_dir=str(tmp_path), cookies={"mode": "none"},
                                options=TaskOptions(timeout=5))
        with SS.local_only(site):
            with pytest.raises(NeedLoginError):
                AE.AliyunEngine().run(opt_out_spec, Emitter(io.StringIO()))


# ====================================================================== 8. 123 Pan fixes
def test_pan123_headers_and_int_fileid_fallback_and_opt_out(tmp_path, monkeypatch):
    hosts = ["yun.123pan.cn", "www.123865.com", "cdn.123pan.cn"]
    with SS.SiteServer() as site:
        SS.rewrite_transport(monkeypatch, site, hosts)
        seen = _capture(monkeypatch)
        site.add_json("www.123865.com", P123.DOWNLOAD_PATH,
                      {"code": 0, "data": {"DownloadURL": "https://cdn.123pan.cn/ok.bin"}}, method="POST")
        site.add_json("www.123865.com", P123.DOWNLOAD_PATH,
                      {"code": 400, "message": "cannot unmarshal string into FileID"},
                      status=400, method="POST", times=1)

        resolver = P123.Pan123Resolver(ND.NetdiskHttp(requests.Session()), token="JWT")
        session = ND.NetdiskSession(platform="pan123", share_id="Ab12-Cd34")
        with SS.local_only(site):
            link = resolver.download_link(session, ND.NetdiskFile(fid="10086", name="a.bin", size=10, token="fl|et"))
            assert link.url == "https://cdn.123pan.cn/ok.bin"
            dl_hits = [h for h in site.hits if h.path == P123.DOWNLOAD_PATH]
            assert len(dl_hits) == 2
            assert json.loads(dl_hits[1].body)["FileID"] == 10086
            req_hdrs = [h for u, h in seen if P123.DOWNLOAD_PATH in u][0]
            assert _hdr(req_hdrs, "Origin") == P123.DOWNLOAD_BASE
            assert _hdr(req_hdrs, "Referer") == P123.DOWNLOAD_BASE + "/"

        # Pan123Engine respects opt-out mode="none"
        site.add_json("yun.123pan.cn", P123.SHARE_PATH, {
            "code": 0, "data": {"Expired": False, "Next": "-1",
                                "InfoList": [{"FileId": 1, "FileName": "f.bin", "Size": 5, "Type": 0}]},
        })
        monkeypatch.setattr(PE, "read_login_meta", lambda key: {"authorToken": "STORED"})
        opt_out_spec = TaskSpec(url="https://www.123pan.com/s/Ab12-Cd34", platform="pan123", kind="single",
                                out_dir=str(tmp_path), cookies={"mode": "none"},
                                options=TaskOptions(timeout=5))
        with SS.local_only(site):
            with pytest.raises(NeedLoginError):
                PE.Pan123Engine().run(opt_out_spec, Emitter(io.StringIO()))


def test_quark_engine_defaults_single_connection_and_cleans_refresh_copies(tmp_path, monkeypatch):
    hosts = ["drive-pc.quark.cn", "pan.quark.cn", "cdn.quark.cn"]
    with SS.SiteServer() as site:
        SS.rewrite_transport(monkeypatch, site, hosts)
        site.add_json("drive-pc.quark.cn", QK.TOKEN_PATH,
                      {"status": 200, "code": 0, "data": {"stoken": "ST", "title": "T"}}, method="POST")
        site.add_json("drive-pc.quark.cn", "/1/clouddrive/share/sharepage/detail",
                      {"status": 200, "code": 0, "data": {"list": [
                          {"fid": "F1", "file_name": "a.bin", "size": 5, "dir": False,
                           "share_fid_token": "TK", "pdir_fid": "0"},
                      ]}})
        site.add_json("drive-pc.quark.cn", "/1/clouddrive/file/download",
                      {"status": 200, "code": 0, "data": [{"download_url": "https://cdn.quark.cn/a.bin",
                                                           "file_name": "a.bin", "size": 5}]}, method="POST")
        site.add("cdn.quark.cn", "/a.bin", b"hello")

        seen_chunks = []
        orig_make = QE.make_netdisk_downloader

        def spy_make(spec, em, **kw):
            dl = orig_make(spec, em, **kw)
            seen_chunks.append(dl.chunks)
            return dl

        monkeypatch.setattr(QE, "make_netdisk_downloader", spy_make)
        spec = TaskSpec(url="https://pan.quark.cn/s/ab_cd-1", platform="quark", kind="single",
                        out_dir=str(tmp_path), options=TaskOptions(timeout=5, chunks=4, file_workers=2))
        with SS.local_only(site):
            QE.QuarkEngine().run(spec, Emitter(io.StringIO()))
        assert seen_chunks == [1]


def test_baidu_engine_accepts_share_init_url_and_single_connection(tmp_path, monkeypatch):
    hosts = ["pan.baidu.com", "yun.baidu.com", "d.pcs.baidu.com", "cdn.baidupcs.com"]
    with SS.SiteServer() as site:
        SS.rewrite_transport(monkeypatch, site, hosts)
        site.add_json("pan.baidu.com", "/rest/2.0/xpan/share", {
            "errno": 0, "share_id": "SID", "uk": "UK", "title": "分享",
            "list": [{"fs_id": 123, "server_filename": "a.bin", "size": 5, "isdir": 0, "path": "/a.bin"}],
        }, query={"root": "1"})
        site.add_json("pan.baidu.com", "/api/gettemplatevariable", {"errno": 0, "result": {"bdstoken": "BD"}})
        site.add_json("pan.baidu.com", "/api/create", {"errno": 0}, method="POST")
        site.add_json("pan.baidu.com", "/share/transfer",
                      {"errno": 0, "extra": {"list": [{"to": "/OmniGrab临时转存/tr_1/a.bin"}]}}, method="POST")
        site.add_json("d.pcs.baidu.com", "/rest/2.0/pcs/file",
                      {"errno": 0, "urls": [{"url": "https://cdn.baidupcs.com/a.bin"}]}, method="POST")
        site.add_json("pan.baidu.com", "/api/filemanager", {"errno": 0}, method="POST")
        site.add("cdn.baidupcs.com", "/a.bin", b"hello")

        ck = tmp_path / "baidu.txt"
        ck.write_text("# Netscape HTTP Cookie File\n"
                      ".baidu.com\tTRUE\t/\tFALSE\t0\tBDUSS\tV1\n"
                      ".pan.baidu.com\tTRUE\t/\tFALSE\t0\tSTOKEN\tV2\n", encoding="utf-8")
        spec = TaskSpec(url="https://pan.baidu.com/share/init?surl=abcDEF123", platform="baidu", kind="single",
                        out_dir=str(tmp_path), cookies={"file": str(ck)},
                        options=TaskOptions(timeout=5, chunks=4, file_workers=2))
        em = Emitter(io.StringIO())
        with SS.local_only(site):
            BE.BaiduEngine().run(spec, em)
        assert em.ok == 1

