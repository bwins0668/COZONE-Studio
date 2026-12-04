"""v0.47 蓝奏云平台注册/路由契约 + netdisk 公共助手（离线，127.0.0.1 only）。

新增平台的窄声明见 test_contracts_v018_platforms.py 的 v0.47 pin；本文件是 v0.47 自己的契约：
路由语料、描述符、开关回退、派生表，以及 NetdiskResolver 抽象的公共行为。
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
import requests

from cozone.core import models as M
from cozone.core import platforms as P
from cozone.core import router, sites
from cozone.core.errors import PermanentError
from cozone.core.events import STOP_OP, Control, StopRequested
from cozone.engines import netdisk as ND
from cozone.gui import theme as T
from tests.site_server import SiteServer, local_only, rewrite_transport

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("url,ident", [
    ("https://wwp.lanzoup.com/iAbCd", "iAbCd"),
    ("https://pan.lanzoui.com/dir1/abc123", "abc123"),
    ("https://lansou.com/xyz", "xyz"),
    ("https://lanzox.net/AbC", "AbC"),
    ("https://up.lanzouq.org/aBcD", "aBcD"),
    ("https://www.ilanzou.com/s/AbC-123_x", "AbC-123_x"),
    ("https://ilanzou.cn/s/xyz", "xyz"),
])
def test_classify_corpus(url, ident):
    route = router.classify(url)
    assert route.platform.value == "lanzou"
    assert route.kind.value == "single"
    assert route.ident == ident
    assert route.url == url  # the link as pasted (query carries the access code)


def test_ident_case_and_pwd_query_survive():
    route = router.classify("https://wwp.lanzoup.com/AbC?pwd=ab12")
    assert route.ident == "AbC"
    assert route.key() == "lanzou:single:AbC"
    assert "pwd=ab12" in route.url


def test_ilanzou_rule_wins_over_lanzou_substring():
    route = router.classify("https://www.ilanzou.com/s/AbC")
    assert route.ident == "AbC"  # not dir=s / id=AbC


@pytest.mark.parametrize("url", ["https://lanzou.com/", "https://wwp.lanzoup.com/",
                                 "https://www.ilanzou.com/"])
def test_non_share_pages_are_unknown(url):
    route = router.classify(url)
    assert route.platform.value == "lanzou" and route.kind.value == "unknown"


def test_host_owner_and_sites_verdict():
    assert P.host_owner("wwp.lanzoup.com") == "lanzou"
    assert P.host_owner("www.ilanzou.com") == "lanzou"
    assert P.host_owner("ilanzou.com.evil.com") == ""
    match = sites.match_cached("https://wwp.lanzoup.com/abc")
    assert match is not None and match.verdict == "owned" and match.owner == "lanzou"


def test_descriptor_contract():
    p = P.info("lanzou")
    assert (p.since, p.kernel, p.engine) == (47, "own", "lanzou_engine:LanzouEngine")
    assert p.colors == ("#53ac9d", "#32675e")
    assert p.case_keys is True and p.bulk == (10, 20, 0)
    assert (p.login, p.probe, p.auto_probe, p.auto_update, p.limit) == (False, False, False, False, 1)
    assert len(p.domains) == 132
    assert "lanzoui.com" in p.domains and "ilanzou.com" in p.domains and "lansou.com" in p.domains
    assert "lanzn.com" in p.domains and "woozooo.com" in p.domains
    assert p.rules and "ilanzou" in p.rules[0].host
    assert p.naming.startswith("下载目录\\lanzou\\")
    assert (T.TOKENS["dark"]["platform:lanzou"], T.TOKENS["light"]["platform:lanzou"]) == p.colors


def test_derived_tables_include_lanzou():
    assert M.Platform("lanzou").value == "lanzou"
    assert "lanzou" in M.LIBRARY_PLATFORMS and "lanzou" in M.NEW_FOLDERS
    assert P.new_in(47) == ("lanzou",) and P.ADDED[-1] == "sites"
    assert M.platform_folder_of(["D:", "dl", "lanzou", "a"], "D:\\dl") == "lanzou"


def test_switch_off_child_interpreter():
    code = ("from cozone.core import platforms as P, router; from cozone import engines as E; "
            "print(P.builtin('lanzou'), 'lanzou' in E.REGISTRY, "
            "router.classify('https://wwp.lanzoup.com/abc').platform.value)")
    env = dict(os.environ, OG_V047_OFF="lanzou")
    result = subprocess.run([sys.executable, "-X", "utf8", "-c", code], cwd=str(ROOT), env=env,
                            capture_output=True, timeout=120)
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")[-500:]
    assert result.stdout.decode("utf-8").strip() == "False False unknown"


def test_extract_urls_bare_lanzou_host():
    assert router.extract_urls("看看 wwp.lanzoup.com/abc 这个") == ["https://wwp.lanzoup.com/abc"]


# ---------------------------------------------------------------- netdisk helpers
@pytest.mark.parametrize("url,expected", [
    ("https://x.com/a?pwd=ab12", "ab12"),
    ("https://x.com/a?pass=cd34", "cd34"),
    ("https://x.com/a?passcode=ef56", "ef56"),
    ("https://x.com/a?password=gh78", "gh78"),
    ("https://x.com/a?PWD=ij90", "ij90"),
    ("https://x.com/a", ""),
    ("https://x.com/a?pwd=", ""),
])
def test_pwd_from_query(url, expected):
    assert ND.pwd_from_query(url) == expected


@pytest.mark.parametrize("text,expected", [
    ("https://x.com/a 提取码：ab12", "ab12"),
    ("链接: https://x.com/a 密码: cd34", "cd34"),
    ("访问码：ef56", "ef56"),
    ("pwd: gh78", "gh78"),
    ("没有码", ""),
])
def test_text_pwd(text, expected):
    assert ND.text_pwd(text) == expected


def test_http_result_helpers():
    result = ND.HttpResult(302, {"Location": "https://x.com/y", "Content-Type": "text/html"}, b'{"a":1}', "https://x.com/a")
    assert result.header("location") == "https://x.com/y"
    assert result.header("missing") == ""
    assert result.is_redirect() and result.location == "https://x.com/y"
    assert result.json() == {"a": 1}
    assert not ND.HttpResult(200, {}, b"", "https://x.com/a").is_redirect()


def test_follow_redirects_and_host_guard(monkeypatch):
    with SiteServer() as server:
        rewrite_transport(monkeypatch, server, ["a.lanzoup.com", "b.lanzoup.com"])
        server.add("a.lanzoup.com", "/x", status=302, headers={"Location": "https://b.lanzoup.com/y"})
        server.add("b.lanzoup.com", "/y", "ok", content_type="text/plain")
        http = ND.NetdiskHttp(requests.Session(), timeout=5)
        with local_only(server) as guard:
            result = http.follow("https://a.lanzoup.com/x", host_ok=lambda h: h.endswith("lanzoup.com"))
            assert result.text == "ok"
            with pytest.raises(PermanentError):
                http.follow("https://a.lanzoup.com/x", host_ok=lambda h: h == "a.lanzoup.com")
        assert guard.count == 0


def test_follow_loop_refused(monkeypatch):
    with SiteServer() as server:
        rewrite_transport(monkeypatch, server, ["a.lanzoup.com"])
        server.add("a.lanzoup.com", "/x", status=302, headers={"Location": "https://a.lanzoup.com/x"})
        http = ND.NetdiskHttp(requests.Session(), timeout=5)
        with local_only(server):
            with pytest.raises(PermanentError, match="循环跳转"):
                http.follow("https://a.lanzoup.com/x")


def test_sleep_is_cancel_aware():
    control = Control()
    control.put({"op": STOP_OP, "why": "test"})
    http = ND.NetdiskHttp(requests.Session(), check=control.check)
    with pytest.raises(StopRequested):
        http.sleep(5)


def test_resolver_defaults():
    class Bare(ND.NetdiskResolver):
        def open_session(self, url, pwd=""):
            raise NotImplementedError

        def list(self, session, dir_id=""):
            raise NotImplementedError

        def download_link(self, session, file):
            raise NotImplementedError

    assert Bare().cleanup("anything") is None
    link = ND.NetdiskLink(url="https://x.com/f")
    assert link.cleanup == "" and link.headers == {} and link.size == 0
    file = ND.NetdiskFile(fid="1", name="n")
    assert file.size == 0 and file.is_dir is False and file.token == ""

# ---------------------------------------------------------------- v0.47 S6: prose access code joins the link
def test_paste_text_access_code_joins_lanzou_link():
    from cozone.core import input_analysis as IA
    cands = IA.candidates_from_text("https://wwp.lanzoup.com/abc 提取码：ab12", 1)
    assert len(cands) == 1
    assert cands[0].url == "https://wwp.lanzoup.com/abc?pwd=ab12"
    assert cands[0].platform == "lanzou"
    assert cands[0].runtime_key == "lanzou:single:abc"  # the code never changes the identity


def test_url_parameter_wins_over_prose_code():
    from cozone.core import input_analysis as IA
    cands = IA.candidates_from_text("https://wwp.lanzoup.com/abc?pwd=zz99 提取码：ab12", 1)
    assert cands[0].url == "https://wwp.lanzoup.com/abc?pwd=zz99"


def test_prose_code_ignored_for_other_platforms():
    from cozone.core import input_analysis as IA
    cands = IA.candidates_from_text("https://example.com/abc 提取码：ab12", 1)
    assert cands[0].url == "https://example.com/abc"


def test_prose_code_on_next_line_fallback():
    from cozone.core import input_analysis as IA
    cands = IA.candidates_from_text("https://wwp.lanzoup.com/abc\n提取码：ab12", 1)
    assert cands[0].url.endswith("?pwd=ab12")


def test_existing_query_gets_ampersand():
    from cozone.core import input_analysis as IA
    cands = IA.candidates_from_text("https://wwp.lanzoup.com/abc?x=1 提取码：ab12", 1)
    assert cands[0].url == "https://wwp.lanzoup.com/abc?x=1&pwd=ab12"
