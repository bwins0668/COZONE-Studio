"""Regression tests for OmniGrab v0.56.0: Thunder decoding, CtFile login-free, Baidu auto-purge, Lanzou domains, Studio-only shell, no-proxy Discover."""
from __future__ import annotations

import base64
import json

from cozone import __version__
from cozone.core import router
from cozone.core.errors import PermanentError
from cozone.core.models import LinkKind, Platform
from cozone.core.netdisk_search_adapters import check_netdisk_link_validity, search_netdisk_sources
from cozone.core.netdisk_search_models import (
    VALIDITY_EXPIRED,
    VALIDITY_UNKNOWN,
    VALIDITY_VALID,
    NetdiskHit,
    NetdiskSource,
)
from cozone.core.netdisk_search_store import default_netdisk_sources
from cozone.engines import get_engine
from cozone.engines.baidu import BaiduResolver
from cozone.engines.ctfile import CtFileResolver
from cozone.engines.lanzou import is_lanzou_host
from cozone.engines.netdisk import HttpResult, NetdiskFile, NetdiskPasswordRequired, NetdiskSession
from cozone.gui import app as gui_app


def test_version_and_studio_only_shell(monkeypatch):
    assert tuple(int(x) for x in __version__.split(".")[:2]) >= (0, 56)
    monkeypatch.setenv("OG_UI_V3", "0")
    monkeypatch.setenv("OG_UI_STUDIO", "0")
    assert gui_app._use_studio_shell() is True


def test_thunder_flashget_qqdl_decoding_and_routing():
    https_target = "https://wwm.lanzn.com/iThunderTest1"
    thunder_http = "thunder://" + base64.b64encode(f"AA{https_target}ZZ".encode("utf-8")).decode("ascii")
    assert router.decode_special_link(thunder_http) == https_target
    r1 = router.classify(thunder_http)
    assert r1.platform == Platform.LANZOU and r1.url == https_target
    assert https_target in router.extract_urls(f"资源链接：{thunder_http}")

    mag = "magnet:?xt=urn:btih:" + "d" * 40
    thunder_mag = "thunder://" + base64.b64encode(f"AA{mag}ZZ".encode("utf-8")).decode("ascii")
    r2 = router.classify(thunder_mag)
    assert r2.platform == Platform.BT and r2.ident == "d" * 40

    fg = "flashget://" + base64.b64encode(f"[FLASHGET]{https_target}[FLASHGET]".encode("utf-8")).decode("ascii") + "&123"
    assert router.decode_special_link(fg) == https_target
    qq = "qqdl://" + base64.b64encode(https_target.encode("utf-8")).decode("ascii")
    assert router.decode_special_link(qq) == https_target


def test_lanzou_new_domains_and_ctfile_login_free_resolver():
    assert is_lanzou_host("wwm.lanzn.com") is True
    assert is_lanzou_host("pan.woozooo.com") is True
    assert router.classify("https://wwm.lanzn.com/iNewDomain9").platform == Platform.LANZOU

    rc1 = router.classify("https://url00.ctfile.com/f/12345-67890-abcdef?p=1234")
    assert rc1.platform == Platform.CTFILE and rc1.kind == LinkKind.SINGLE and rc1.ident == "12345-67890-abcdef"
    rc2 = router.classify("https://474b.com/d/999-888-777")
    assert rc2.platform == Platform.CTFILE and rc2.kind == LinkKind.COLLECTION
    assert get_engine("ctfile").key == "ctfile"

    class _FakeHttp:
        def __init__(self, responses):
            self.responses = list(responses)

        def get(self, url, headers=None):
            code, payload = self.responses.pop(0)
            return HttpResult(status=code, body=json.dumps(payload).encode("utf-8"), url=url, headers={})

    # Happy path: completely login-free download link
    http = _FakeHttp([
        (200, {"code": 200, "file": {"userid": "42", "file_id": "99", "file_name": "demo.zip", "file_size": "12 MB", "file_chk": "chk123"}}),
        (200, {"code": 200, "downurl": "https://cdn.ctfile.com/free/demo.zip"}),
    ])
    res = CtFileResolver(http)
    sess = res.open_session("https://url00.ctfile.com/f/12345-67890-abcdef", "1234")
    files = res.list(sess)
    assert len(files) == 1 and files[0].name == "demo.zip"
    link = res.download_link(sess, files[0])
    assert link.url == "https://cdn.ctfile.com/free/demo.zip"

    # Password required (401)
    http_pwd = _FakeHttp([(401, {"code": 401, "message": "需要访问密码"})])
    try:
        CtFileResolver(http_pwd).open_session("https://url00.ctfile.com/f/12345-67890-abcdef")
        raise AssertionError("expected NetdiskPasswordRequired")
    except NetdiskPasswordRequired:
        pass


def test_baidu_auto_purge_temp_root_on_space_full():
    class _FakeCookie:
        def __init__(self, name, value):
            self.name = name
            self.value = value
            self.domain = ".baidu.com"

    class _FakeSess:
        def __init__(self):
            self.cookies = [_FakeCookie("BDUSS", "bduss_ok"), _FakeCookie("STOKEN", "stoken_ok")]
            self.deleted = []

        def request(self, method, url, headers=None, data=None, **kw):
            if "opera=delete" in url and data:
                self.deleted.append(data.get("filelist"))

            class _Resp:
                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

            return _Resp()

    class _FakeBaiduHttp:
        def __init__(self, fail_second=False):
            self.session = _FakeSess()
            self.timeout = 10
            self.transfer_calls = 0
            self.fail_second = fail_second

        def set_cookie(self, *a, **kw):
            pass

        def get(self, url, headers=None):
            if "gettemplatevariable" in url:
                return HttpResult(status=200, url=url, headers={}, body=json.dumps({"errno": 0, "result": {"bdstoken": "tok1"}}).encode("utf-8"))
            if "/api/quota" in url:
                return HttpResult(status=200, url=url, headers={}, body=json.dumps({"errno": 0, "total": 5 * 1024**3, "used": 4900 * 1024**2}).encode("utf-8"))
            return HttpResult(status=200, url=url, headers={}, body=json.dumps({"errno": 0}).encode("utf-8"))

        def post_form(self, url, fields, headers=None):
            if "/api/create" in url:
                return HttpResult(status=200, url=url, headers={}, body=json.dumps({"errno": 0}).encode("utf-8"))
            if "/share/transfer" in url:
                self.transfer_calls += 1
                if self.transfer_calls == 1 or self.fail_second:
                    return HttpResult(status=200, url=url, headers={}, body=json.dumps({"errno": -32, "show_msg": "剩余空间不足"}).encode("utf-8"))
                return HttpResult(status=200, url=url, headers={}, body=json.dumps({"errno": 0, "extra": {"list": [{"to": "/OmniGrab临时转存/tr/a.mp4"}]}}).encode("utf-8"))
            return HttpResult(status=200, url=url, headers={}, body=json.dumps({"errno": 0}).encode("utf-8"))

        def fetch(self, method, url, headers=None, data=None):
            return HttpResult(status=200, url=url, headers={}, body=json.dumps({"errno": 0, "urls": [{"url": "https://d.pcs.baidu.com/ok", "encrypt": 0}]}).encode("utf-8"))

    # Case 1: first transfer hits space full -> auto-purges /OmniGrab临时转存 -> second transfer succeeds silently
    http1 = _FakeBaiduHttp(fail_second=False)
    r1 = BaiduResolver(http1)
    sess = NetdiskSession(platform="baidu", share_id="abc", title="t", pwd="", root_id="/", state={"share_id": "1", "uk": "2", "sekey": ""})
    link = r1.download_link(sess, NetdiskFile(fid="10", name="a.mp4", size=50 * 1024 * 1024, is_dir=False, token="10"))
    assert link.url == "https://d.pcs.baidu.com/ok"
    assert http1.transfer_calls == 2
    assert any("OmniGrab临时转存" in str(json.loads(d)) for d in http1.session.deleted)

    # Case 2: still full after purge -> reports exact remaining MB via /api/quota
    http2 = _FakeBaiduHttp(fail_second=True)
    r2 = BaiduResolver(http2)
    try:
        r2.download_link(sess, NetdiskFile(fid="10", name="big.iso", size=600 * 1024 * 1024, is_dir=False, token="10"))
        raise AssertionError("expected PermanentError")
    except PermanentError as exc:
        assert "剩余约" in str(exc) and "600 MB" in str(exc)


def test_no_proxy_discover_defaults_skip_proxy_sources_and_honest_validity():
    defs = default_netdisk_sources()
    assert not any(s.enabled and s.needs_proxy for s in defs)

    tg_src = NetdiskSource(id="tg1", name="TG", kind="tg_web", channels=("ch1",), enabled=True, needs_proxy=True)
    hits, states = search_netdisk_sources([tg_src], "测试", proxy=None, proxy_provider=None)
    assert hits == ()
    assert states["tg1"]["state"] == "needs_proxy"

    # Honest validity check: SPA Quark 200 HTML -> UNKNOWN (not false VALID); Lanzou/CtFile -> VALID
    qk = NetdiskHit(platform="quark", title="q", url="https://pan.quark.cn/s/abc123456")
    lz = NetdiskHit(platform="lanzou", title="l", url="https://wwm.lanzn.com/iTest123")
    ct = NetdiskHit(platform="ctfile", title="c", url="https://url00.ctfile.com/f/1-2-3")
    assert check_netdisk_link_validity(qk, fetcher=lambda u, **kw: (200, "<html>SPA shell</html>", u)) == VALIDITY_UNKNOWN
    assert check_netdisk_link_validity(qk, fetcher=lambda u, **kw: (200, "<html>来晚了，该分享已失效</html>", u)) == VALIDITY_EXPIRED
    assert check_netdisk_link_validity(lz, fetcher=lambda u, **kw: (200, "<html>lanzou file</html>", u)) == VALIDITY_VALID
    assert check_netdisk_link_validity(ct, fetcher=lambda u, **kw: (200, "<html>ctfile</html>", u)) == VALIDITY_VALID
