"""v0.47 蓝奏云匿名分享协议：纯函数变换 + SiteServer 上的完整离线链路（夹具全部手写，无真实站点响应）。

Every walk runs behind ``local_only``; the download node lives outside the share family on purpose
(the probe follows any host, the share pages never do).  Long hex vectors are built programmatically,
and the expected WAF cookie is computed by the *inverse scatter* of the position table so it
cross-checks the production gather instead of repeating it.  NetdiskHttp is deliberately built
without a UA of its own: every request must carry the protocol UA from the resolver.
"""
from __future__ import annotations

import json
import random
from string import hexdigits
from urllib.parse import parse_qs

import pytest
import requests
import requests.adapters

import site_server as SS
from cozone.core.errors import PermanentError, RateLimitedError, TransientError
from cozone.engines import lanzou as LZ
from cozone.engines.netdisk import NetdiskHttp, NetdiskPasswordRequired, NetdiskVerifyRequired

SHARE = "wwp.lanzoup.com"
NODE = "down.lanzoucdn.com"
HOSTS = (SHARE, NODE)

# The protocol constants restated independently of the module under test.
POS = (15, 35, 29, 24, 33, 16, 1, 38, 10, 9, 19, 31, 40, 27, 22, 23, 25, 13, 6, 11,
       39, 18, 20, 8, 14, 21, 32, 26, 2, 30, 7, 4, 17, 5, 3, 28, 34, 37, 12, 36)
MASK_BYTES = bytes((48, 0, 23, 96, 0, 133, 96, 6, 6, 21, 1, 83, 48, 3, 105, 0, 39, 128, 3, 117))

FORM_VARS = ("var ajaxdata = 'KEYVAL';var wp_sign = 'SIGN123';var signs = 'SIGNSVAL';"
             "var websign = '';var kdns = 1;")
FOLDER_HTML = (
    '<html><head><title>蓝奏云</title></head><body><div class="n">合集</div>'
    '<div class="filemore">文件夹</div><script src="/filemoreajax.php"></script>'
    "<script>var lx = '7';var fid = 'FID9';var uid = 'UID3';"
    "var tvar = 'TVALUE';var kvar = 'KVALUE';var cfg = {'t':tvar,'k':kvar};</script>"
    "</body></html>"
)
VERIFY_HTML = ("<html><body><a>验证并下载</a><script>$.ajax({url:'ajax.php',"
               "data: {'file':'F123','sign':'SIG9'},type:'post'});</script></body></html>")


def expected_acw(arg1: str) -> str:
    """Scatter every source char through the inverse position table, then XOR with the mask."""
    destination = [0] * 40
    for slot, source in enumerate(POS):
        destination[source - 1] = slot
    slots = [""] * 40
    for index, char in enumerate(arg1):
        slots[destination[index]] = char
    mixed = "".join(slots)
    return "".join(f"{int(mixed[i:i + 2], 16) ^ MASK_BYTES[i // 2]:02x}" for i in range(0, 40, 2))


def cyclic_arg1() -> str:
    return "".join(hexdigits[i % 16] for i in range(40))


# --------------------------------------------------------------------------- harness
def wire(monkeypatch, server, hosts=HOSTS, capture=False):
    """A resolver over the offline server; ``capture`` records each (url, headers) actually sent
    (a test-side wrapper installed after rewrite_transport, so the public host is preserved)."""
    SS.rewrite_transport(monkeypatch, server, list(hosts))
    seen: list = []
    if capture:
        inner = requests.adapters.HTTPAdapter.send

        def send(adapter, request, *args, **kwargs):
            seen.append((request.url, dict(request.headers)))
            return inner(adapter, request, *args, **kwargs)

        monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    session = requests.Session()
    session.trust_env = False
    return LZ.LanzouResolver(NetdiskHttp(session)), seen


def no_wait(monkeypatch):
    """Record the resolver's pacing instead of waiting out the long 2s verification pause."""
    waits: list = []
    monkeypatch.setattr(NetdiskHttp, "sleep", lambda self, seconds: waits.append(seconds))
    return waits


def share_html(name="周报.zip", size="1.5 M", iframe="/fn/abc", extra=""):
    parts = ["<html><head><title>", name, " - 蓝奏云</title></head><body>",
             '<div class="n">', name, '</div><div class="d">文件大小：', size, "</div>", extra]
    if iframe:
        parts += ['<iframe src="', iframe, '" frameborder="0"></iframe>']
    parts.append("</body></html>")
    return "".join(parts)


def fn_html(file_id="123", endpoint="ajaxm"):
    return ("<html><body><script>" + FORM_VARS + "</script>"
            + f'<a href="/{endpoint}.php?file={file_id}">下载</a></body></html>')


def direct_chain(server, path, file_id, tail=None, payload=None, body=None, ctype="application/json"):
    """A share page carrying the download form itself (no iframe) plus its ajax answer."""
    server.add(SHARE, path, share_html(iframe="", extra="<script>" + FORM_VARS + "</script>"
                                       + f'<a href="/ajaxm.php?file={file_id}">下载</a>'))
    answer = payload if payload is not None else {"zt": 1, "dom": f"https://{NODE}", "url": tail or f"t{file_id}"}
    if body is not None:
        server.add(SHARE, "/ajaxm.php", body, method="POST", query={"file": file_id}, content_type=ctype)
    else:
        server.add_json(SHARE, "/ajaxm.php", answer, method="POST", query={"file": file_id})
    return f"https://{SHARE}{path}"


def iframe_chain(server, path="/iABC123", fn_path="/fn/abc", file_id="123", endpoint="ajaxm",
                 payload=None, extra=""):
    server.add(SHARE, path, share_html(iframe=fn_path, extra=extra))
    server.add(SHARE, fn_path, fn_html(file_id=file_id, endpoint=endpoint))
    answer = payload if payload is not None else {"zt": 1, "dom": f"https://{NODE}", "url": "tok?x=1",
                                                 "inf": "周报.zip"}
    server.add_json(SHARE, f"/{endpoint}.php", answer, method="POST", query={"file": file_id})
    return f"https://{SHARE}{path}"


def folder_ajax(server, answer):
    """``answer(fields, raw_body) -> dict`` for POST /filemoreajax.php."""
    def body(hit):
        raw = hit.body.decode("utf-8")
        fields = parse_qs(raw, keep_blank_values=True)
        return 200, {"Content-Type": "application/json"}, json.dumps(answer(fields, raw), ensure_ascii=False)
    server.add(SHARE, "/filemoreajax.php", body, method="POST")


def form_of(hit) -> dict:
    return {k: v[0] for k, v in parse_qs(hit.body.decode("utf-8"), keep_blank_values=True).items()}


def keys_of(hit) -> list:
    return [part.split("=", 1)[0] for part in hit.body.decode("utf-8").split("&")]


# --------------------------------------------------------------------------- pure functions
def test_acw_sc_v2_matches_the_inverse_scatter_and_extracts_arg1():
    assert LZ._POS == POS and LZ._MASK == MASK_BYTES.hex() and len(LZ._MASK) == 40
    arg1 = cyclic_arg1()
    assert LZ.acw_sc_v2(arg1) == expected_acw(arg1)
    assert len(LZ.acw_sc_v2(arg1)) == 40
    page = "<html><script>var arg1='" + arg1 + "';</script></html>"
    assert LZ.challenge_cookie(page) == expected_acw(arg1)
    assert not LZ.challenge_cookie("<html>正常页面</html>")
    assert not LZ.challenge_cookie("arg1='0123'")


def test_acw_sc_v2_random_vectors():
    rng = random.Random(47)
    for _ in range(24):
        arg1 = "".join(rng.choice(hexdigits) for _ in range(40))
        assert LZ.acw_sc_v2(arg1) == expected_acw(arg1)
    assert LZ.acw_sc_v2("0" * 40) == MASK_BYTES.hex()


def test_is_lanzou_host_family_and_impostors():
    for host in ("wwp.lanzoup.com", "pan.lanzoui.com", "lansou.com", "lanzox.net", "lanzou.com",
                 "a.b.lanzouu.org", "lansou.cn", "WWP.LANZOUP.COM", "www.lanzoux.com"):
        assert LZ.is_lanzou_host(host), host
    for host in ("ilanzou.com", "www.ilanzou.com", "lanzou.com.evil.com", "evil lanzou.com",
                 "xlanzou.com", "lanzou.xyz", "lanzo.cn", "", "127.0.0.1"):
        assert not LZ.is_lanzou_host(host), host


def test_normalize_upgrades_scheme_and_trims():
    assert LZ.normalize("http://wwp.lanzoup.com/abc/") == "https://wwp.lanzoup.com/abc"
    assert LZ.normalize("https://wwp.lanzoup.com/abc/#frag") == "https://wwp.lanzoup.com/abc"
    assert LZ.normalize("https://wwp.lanzoup.com/abc?pwd=1234") == "https://wwp.lanzoup.com/abc?pwd=1234"
    assert LZ.normalize("https://wwp.lanzoup.com/") == "https://wwp.lanzoup.com"


def test_js_var_raw_and_indirect_reference():
    html = ("var a = 'A1';let b = \"B1\";const c = 'C1';d = 'D1';var num = 7;"
            "var tvar = 'TVALUE';var kvar = 'KVALUE';var cfg = {'t':tvar,'k':kvar};")
    assert LZ.js_var(html, "a") == "A1"
    assert LZ.js_var(html, "b") == "B1"
    assert LZ.js_var(html, "c") == "C1"
    assert LZ.js_var(html, "d") == "D1"
    assert not LZ.js_var(html, "missing")
    assert LZ.js_var_raw(html, "num") == "7"
    assert LZ.js_var_raw(html, "a") == "A1"
    assert not LZ.js_var_raw(html, "d")
    assert LZ.indirect_var(html, "t") == "TVALUE"
    assert LZ.indirect_var(html, "k") == "KVALUE"
    assert not LZ.indirect_var(html, "nope")


def test_input_value_both_attribute_orders():
    html = ('<input name="sign" value="S1"><input value="S2" name="sign2">'
            '<input name="signs" value="NOT"><input name="websignkey" value="K9">')
    assert LZ.input_value(html, "sign") == "S1"
    assert LZ.input_value(html, "sign2") == "S2"
    assert LZ.input_value(html, "signs") == "NOT"
    assert LZ.input_value(html, "websignkey") == "K9"
    assert not LZ.input_value(html, "absent")


def test_ajax_url_priority_chain():
    origin = f"https://{SHARE}"
    both = ("var domain1 = 'https://d1.lanzou.com/ajaxm.php?file=9';"
            "var domain2 = 'https://d2.lanzou.com/ajaxfile.php?file=9';")
    assert LZ.ajax_url(both, origin, "9", False) == "https://d1.lanzou.com/ajaxm.php?file=9"
    second = "var domain1 = 'https://d1.lanzou.com';var domain2 = 'https://d2.lanzou.com/ajaxm.php?file=9';"
    assert LZ.ajax_url(second, origin, "9", False) == "https://d2.lanzou.com/ajaxm.php?file=9"
    absolute = f'<a href="https://{NODE}/ajaxfile.php?file=77">x</a>'
    assert LZ.ajax_url(absolute, origin, "77", False) == f"https://{NODE}/ajaxfile.php?file=77"
    relative = '<a href="/ajaxfile.php?file=77">x</a>'
    assert LZ.ajax_url(relative, origin, "77", False) == f"{origin}/ajaxfile.php?file=77"
    assert LZ.ajax_url("<html></html>", origin, "5", False) == f"{origin}/ajaxm.php?file=5"
    assert LZ.ajax_url("<html></html>", origin, "5", True) == f"{origin}/ajaxfile.php?file=5"


def test_extract_title_and_its_fallbacks():
    assert LZ.extract_title("<title>周报.zip - 蓝奏云</title>") == "周报.zip"
    assert LZ.extract_title("<title>蓝奏云</title>") == ""
    assert LZ.extract_title('<title>蓝奏云</title><div class="n">名字.mp4</div>') == "名字.mp4"
    assert LZ.extract_title('<title>请输入密码 - 蓝奏云</title><div class="b"><span>包.rar</span></div>') == "包.rar"
    assert LZ.extract_title("<title>文件</title><script>var filename='脚本.py';</script>") == "脚本.py"
    assert LZ.extract_title('<div id="filenajax">末尾.txt</div>') == "末尾.txt"
    assert LZ.extract_title("<html></html>") == ""


def test_parse_display_size_units_and_labels():
    assert LZ.parse_display_size("文件大小：1.5 M") == 1572864
    assert LZ.parse_display_size("大小:2048") == 2048
    assert LZ.parse_display_size("文件大小：<span>3 K</span>") == 3072
    assert LZ.parse_display_size("文件大小：2 G") == 2 * 1024 ** 3
    assert LZ.parse_display_size("1T") == 1024 ** 4
    assert LZ.parse_display_size("1.5 M") == 1572864
    assert LZ.parse_display_size("2048") == 2048
    assert LZ.parse_display_size("没有大小") == 0
    assert LZ.parse_display_size("") == 0


def test_validate_ajax_classifies_the_answer():
    assert LZ.validate_ajax({"zt": 1, "dom": f"https://{NODE}", "url": "abc?x=1"}) is None
    for inf in ("密码不正确", "提取码错误"):
        with pytest.raises(NetdiskPasswordRequired):
            LZ.validate_ajax({"zt": 0, "inf": inf})
    for inf in ("文件已取消分享", "文件不存在", "链接已过期", "文件被删除", "说不清"):
        with pytest.raises(PermanentError):
            LZ.validate_ajax({"zt": 0, "inf": inf})
    for inf in ("请求过于频繁", "下载次数已用完", "请稍后再试"):
        with pytest.raises(RateLimitedError):
            LZ.validate_ajax({"zt": 0, "inf": inf})


# --------------------------------------------------------------------------- single file
def test_single_file_guest_chain_headers_and_request_count(monkeypatch):
    with SS.SiteServer() as server:
        iframe_chain(server)
        server.add(NODE, "/file/tok", b"", status=302, query={"x": "1"},
                   headers={"Location": f"https://{NODE}/final/xyz"})
        server.add(NODE, "/final/xyz", b"\0" * 4096)
        resolver, seen = wire(monkeypatch, server, capture=True)
        with SS.local_only(server) as guard:
            session = resolver.open_session(f"https://{SHARE}/iABC123")
            files = resolver.list(session)
            assert [f.name for f in files] == ["周报.zip"] and files[0].size == 1572864
            assert files[0].fid == session.share_id == f"https://{SHARE}/iABC123"
            link = resolver.download_link(session, files[0])
        assert guard.count == 0
        assert link.url == f"https://{NODE}/final/xyz" and link.size == 4096 and link.name == "周报.zip"
        assert link.headers == {"User-Agent": LZ.LANZOU_UA, "Referer": f"https://{NODE}/", "Cookie": "down_ip=1"}
        posts = [h for h in server.hits if h.method == "POST"]
        assert len(posts) == 1
        assert keys_of(posts[0]) == ["action", "sign", "signs", "websignkey", "websign", "kd", "ves"]
        assert form_of(posts[0]) == {"action": "downprocess", "sign": "SIGN123", "signs": "SIGNSVAL",
                                     "websignkey": "KEYVAL", "websign": "", "kd": "1", "ves": "1"}
        ajax_headers = [h for u, h in seen if u == f"https://{SHARE}/ajaxm.php?file=123"][0]
        assert ajax_headers["Referer"] == f"https://{SHARE}/iABC123"
        assert ajax_headers["Origin"] == f"https://{SHARE}"
        assert ajax_headers["X-Requested-With"] == "XMLHttpRequest"
        assert ajax_headers["User-Agent"] == LZ.LANZOU_UA
        first = [h for u, h in seen if u == f"https://{SHARE}/iABC123"][0]
        assert first["Referer"] == f"https://{SHARE}/iABC123" and first["User-Agent"] == LZ.LANZOU_UA
        frame = [h for u, h in seen if u == f"https://{SHARE}/fn/abc"][0]
        assert frame["Referer"] == f"https://{SHARE}/iABC123" and frame["User-Agent"] == LZ.LANZOU_UA
        hop = [h for u, h in seen if u == f"https://{NODE}/file/tok?x=1"][0]
        assert hop["Referer"] == f"https://{SHARE}/" and "down_ip=1" in hop.get("Cookie", "")
        assert hop["User-Agent"] == LZ.LANZOU_UA
        assert server.count() == 5
        assert server.count(NODE, "/final/xyz", "HEAD") == 1


def test_open_session_password_gate(monkeypatch):
    with SS.SiteServer() as server:
        server.add(SHARE, "/iPWD", share_html(iframe="", extra='<div id="pwbox">请输入密码</div>'))
        resolver, _ = wire(monkeypatch, server)
        with SS.local_only(server) as guard:
            with pytest.raises(NetdiskPasswordRequired) as err:
                resolver.open_session(f"https://{SHARE}/iPWD")
            assert "?pwd=xxxx" in str(err.value)
            session = resolver.open_session(f"https://{SHARE}/iPWD", pwd="abcd")
            assert session.pwd == "abcd" and session.platform == "lanzou"
            assert session.share_id == f"https://{SHARE}/iPWD"
            assert resolver.list(session)[0].name == "周报.zip"
        assert guard.count == 0 and server.count() == 2


def test_password_share_posts_code_and_kd(monkeypatch):
    with SS.SiteServer() as server:
        iframe_chain(server, path="/iPWD", fn_path="/fn/pwd", endpoint="ajaxfile",
                     extra='<div id="pwbox">请输入密码</div>')
        server.add(NODE, "/file/tok", b"\0" * 1024, query={"x": "1"})
        resolver, _ = wire(monkeypatch, server)
        with SS.local_only(server) as guard:
            session = resolver.open_session(f"https://{SHARE}/iPWD", pwd="abcd")
            link = resolver.download_link(session, resolver.list(session)[0])
        assert guard.count == 0 and link.size == 1024
        post = [h for h in server.hits if h.method == "POST"][0]
        assert post.path == "/ajaxfile.php"
        assert keys_of(post) == ["action", "sign", "p", "kd"]
        assert form_of(post) == {"action": "downprocess", "sign": "SIGN123", "p": "abcd", "kd": "1"}


def test_ajax_wrong_code_inf_asks_for_password(monkeypatch):
    with SS.SiteServer() as server:
        iframe_chain(server, payload={"zt": 0, "inf": "密码不正确"})
        resolver, _ = wire(monkeypatch, server)
        with SS.local_only(server) as guard:
            session = resolver.open_session(f"https://{SHARE}/iABC123", pwd="wrong")
            with pytest.raises(NetdiskPasswordRequired):
                resolver.download_link(session, resolver.list(session)[0])
        assert guard.count == 0 and server.count() == 3


def test_ajax_html_answer_is_a_verification(monkeypatch):
    with SS.SiteServer() as server:
        direct_chain(server, "/iHTML", "321", body="<html>滑块验证</html>", ctype="text/html")
        resolver, _ = wire(monkeypatch, server)
        with SS.local_only(server) as guard:
            session = resolver.open_session(f"https://{SHARE}/iHTML")
            with pytest.raises(NetdiskVerifyRequired) as err:
                resolver.download_link(session, resolver.list(session)[0])
        assert guard.count == 0 and "验证" in str(err.value)


# --------------------------------------------------------------------------- folders
def test_folder_wrong_code_zt3(monkeypatch):
    with SS.SiteServer() as server:
        server.add(SHARE, "/iF", FOLDER_HTML)
        folder_ajax(server, lambda fields, raw: {"zt": 3, "info": "提取码错误"})
        resolver, _ = wire(monkeypatch, server)
        with SS.local_only(server) as guard:
            session = resolver.open_session(f"https://{SHARE}/iF", pwd="abcd")
            with pytest.raises(NetdiskPasswordRequired):
                resolver.list(session)
        assert guard.count == 0 and server.count() == 2


def test_folder_paging_fields_dedupe_and_tokens(monkeypatch):
    pages = {
        1: {"zt": 1, "text": [{"id": "a1", "name_all": "一.zip", "size": "1.5 M", "time": "2026-01-01"},
                              {"id": "a2", "name": "二.mp4", "size": "2048", "time": "2026-01-02"}]},
        2: {"zt": 1, "text": [{"id": "a2", "name_all": "二.mp4", "size": "2048"},
                              {"id": "a3", "name_all": "三.txt", "size": "3 K"}]},
        3: {"zt": 2},
    }
    sent: list = []

    def answer(fields, raw):
        sent.append((fields, raw))
        return pages[int(fields["pg"][0])]

    with SS.SiteServer() as server:
        server.add(SHARE, "/iF", FOLDER_HTML)
        folder_ajax(server, answer)
        resolver, _ = wire(monkeypatch, server)
        with SS.local_only(server) as guard:
            session = resolver.open_session(f"https://{SHARE}/iF")
            assert session.title == "合集"
            files = resolver.list(session)
        assert guard.count == 0
        assert [f.fid for f in files] == ["a1", "a2", "a3"]
        assert [f.name for f in files] == ["一.zip", "二.mp4", "三.txt"]
        assert [f.size for f in files] == [1572864, 2048, 3072]
        assert [f.token for f in files] == [f"https://{SHARE}/{i}" for i in ("a1", "a2", "a3")]
        assert files[0].modified == "2026-01-01"
        assert len(sent) == 3 and [f["pg"][0] for f, _ in sent] == ["1", "2", "3"]
        assert [part.split("=", 1)[0] for part in sent[0][1].split("&")] == [
            "lx", "fid", "uid", "pg", "rep", "t", "k", "up", "vip", "webfoldersign", "pwd"]
        assert sent[0][0] == {"lx": ["7"], "fid": ["FID9"], "uid": ["UID3"], "pg": ["1"], "rep": ["0"],
                              "t": ["TVALUE"], "k": ["KVALUE"], "up": ["1"], "vip": ["0"],
                              "webfoldersign": [""], "pwd": [""]}
        assert server.count() == 4 and server.count(SHARE, "/filemoreajax.php", "POST") == 3


def test_folder_rate_limit_once_then_success(monkeypatch):
    calls = []

    def answer(fields, raw):
        calls.append(fields["pg"][0])
        if len(calls) == 1:
            return {"zt": 4, "info": "请求过于频繁"}
        if len(calls) == 2:
            return {"zt": 1, "text": [{"id": "b1", "name_all": "限速后.zip", "size": "2 K"}]}
        return {"zt": 2}

    with SS.SiteServer() as server:
        server.add(SHARE, "/iF", FOLDER_HTML)
        folder_ajax(server, answer)
        resolver, _ = wire(monkeypatch, server)
        with SS.local_only(server) as guard:
            files = resolver.list(resolver.open_session(f"https://{SHARE}/iF"))
        assert guard.count == 0
        assert calls == ["1", "1", "2"] and [f.fid for f in files] == ["b1"] and files[0].size == 2048


def test_folder_persistent_rate_limit_stops(monkeypatch):
    with SS.SiteServer() as server:
        server.add(SHARE, "/iF", FOLDER_HTML)
        folder_ajax(server, lambda fields, raw: {"zt": 4, "info": "请求过于频繁"})
        resolver, _ = wire(monkeypatch, server)
        with SS.local_only(server) as guard:
            with pytest.raises(RateLimitedError):
                resolver.list(resolver.open_session(f"https://{SHARE}/iF"))
        assert guard.count == 0 and server.count(SHARE, "/filemoreajax.php", "POST") == 4


# --------------------------------------------------------------------------- WAF challenge
def test_share_page_waf_challenge_cookie_is_sent_on_retry(monkeypatch):
    arg1 = cyclic_arg1()
    with SS.SiteServer() as server:
        server.add(SHARE, "/iWAF", share_html(iframe="", extra="<script>" + FORM_VARS + "</script>"))
        server.add(SHARE, "/iWAF", "<html><script>var arg1='" + arg1 + "';</script></html>", times=1)
        resolver, seen = wire(monkeypatch, server, capture=True)
        with SS.local_only(server) as guard:
            session = resolver.open_session(f"https://{SHARE}/iWAF")
            assert resolver.list(session)[0].name == "周报.zip"
        assert guard.count == 0 and server.count() == 2
        gets = [h for u, h in seen if u == f"https://{SHARE}/iWAF"]
        assert len(gets) == 2 and "acw_sc__v2" not in gets[0].get("Cookie", "")
        assert "acw_sc__v2=" + expected_acw(arg1) in gets[1]["Cookie"]


def test_share_page_second_challenge_needs_a_human(monkeypatch):
    arg1 = "".join(hexdigits[(i * 7) % 16] for i in range(40))
    with SS.SiteServer() as server:
        server.add(SHARE, "/iWAF2", "<html><script>var arg1='" + arg1 + "';</script></html>")
        resolver, _ = wire(monkeypatch, server)
        with SS.local_only(server) as guard:
            with pytest.raises(NetdiskVerifyRequired):
                resolver.open_session(f"https://{SHARE}/iWAF2")
        assert guard.count == 0 and server.count(SHARE, "/iWAF2") == 2


# --------------------------------------------------------------------------- node verification
def test_verify_and_download_form_hands_off_to_the_direct_link(monkeypatch):
    with SS.SiteServer() as server:
        direct_chain(server, "/iV", "555", tail="tok")
        server.add(NODE, "/file/tok", VERIFY_HTML, headers={"Content-Type": "text/html; charset=utf-8"})
        server.add_json(NODE, "/file/ajax.php", {"zt": 1, "url": "/final/ok"}, method="POST")
        server.add(NODE, "/final/ok", b"\0" * 2048)
        resolver, seen = wire(monkeypatch, server, capture=True)
        waits = no_wait(monkeypatch)
        with SS.local_only(server) as guard:
            session = resolver.open_session(f"https://{SHARE}/iV")
            link = resolver.download_link(session, resolver.list(session)[0])
        assert guard.count == 0 and waits == [2.0]
        assert link.url == f"https://{NODE}/final/ok" and link.size == 2048
        post = [h for h in server.hits if h.host == NODE and h.method == "POST"][0]
        assert post.path == "/file/ajax.php"
        assert form_of(post) == {"file": "F123", "el": "2", "sign": "SIG9"}
        headers = [h for u, h in seen if u == f"https://{NODE}/file/ajax.php"][0]
        assert headers["Referer"] == f"https://{NODE}/file/tok" and headers["Origin"] == f"https://{NODE}"
        assert server.count() == 6


def test_verify_sign_error_is_permanent(monkeypatch):
    with SS.SiteServer() as server:
        direct_chain(server, "/iV", "556", tail="tok")
        server.add(NODE, "/file/tok", VERIFY_HTML, headers={"Content-Type": "text/html; charset=utf-8"})
        server.add_json(NODE, "/file/ajax.php", {"zt": 1, "url": "?SignError"}, method="POST")
        resolver, _ = wire(monkeypatch, server)
        waits = no_wait(monkeypatch)
        with SS.local_only(server) as guard:
            session = resolver.open_session(f"https://{SHARE}/iV")
            with pytest.raises(PermanentError) as err:
                resolver.download_link(session, resolver.list(session)[0])
        assert guard.count == 0 and waits == [2.0] and "过期" in str(err.value)
        assert server.count(NODE, "/file/ajax.php", "POST") == 1


def test_final_html_without_challenge_or_verification(monkeypatch):
    with SS.SiteServer() as server:
        direct_chain(server, "/iH", "557", tail="tok")
        server.add(NODE, "/file/tok", "<html>请稍后再试</html>",
                   headers={"Content-Type": "text/html; charset=utf-8"})
        resolver, _ = wire(monkeypatch, server)
        with SS.local_only(server) as guard:
            session = resolver.open_session(f"https://{SHARE}/iH")
            with pytest.raises(NetdiskVerifyRequired):
                resolver.download_link(session, resolver.list(session)[0])
        assert guard.count == 0 and server.count(NODE, "/file/tok", "GET") == 1


# --------------------------------------------------------------------------- probe failures
def test_probe_dead_statuses_are_permanent(monkeypatch):
    with SS.SiteServer() as server:
        for status in (403, 404, 410):
            direct_chain(server, f"/i{status}", str(status))
            server.add(NODE, f"/file/t{status}", b"", status=status)
        resolver, _ = wire(monkeypatch, server)
        with SS.local_only(server) as guard:
            for status in (403, 404, 410):
                session = resolver.open_session(f"https://{SHARE}/i{status}")
                with pytest.raises(PermanentError) as err:
                    resolver.download_link(session, resolver.list(session)[0])
                assert "失效" in str(err.value)
        assert guard.count == 0 and server.count() == 9


def test_probe_429_is_rate_limited(monkeypatch):
    with SS.SiteServer() as server:
        direct_chain(server, "/i429", "429")
        server.add(NODE, "/file/t429", b"", status=429)
        resolver, _ = wire(monkeypatch, server)
        with SS.local_only(server) as guard:
            session = resolver.open_session(f"https://{SHARE}/i429")
            with pytest.raises(RateLimitedError):
                resolver.download_link(session, resolver.list(session)[0])
        assert guard.count == 0 and server.count() == 3


def test_probe_redirect_loop_is_permanent(monkeypatch):
    with SS.SiteServer() as server:
        direct_chain(server, "/iLoop", "900", tail="loop")
        server.add(NODE, "/file/loop", b"", status=302, headers={"Location": f"https://{NODE}/file/loop"})
        resolver, _ = wire(monkeypatch, server)
        with SS.local_only(server) as guard:
            session = resolver.open_session(f"https://{SHARE}/iLoop")
            with pytest.raises(PermanentError) as err:
                resolver.download_link(session, resolver.list(session)[0])
        assert guard.count == 0 and "循环" in str(err.value)
        assert server.count(NODE, "/file/loop", "HEAD") == 1


def test_cross_origin_iframe_is_refused(monkeypatch):
    with SS.SiteServer() as server:
        server.add(SHARE, "/iX", share_html(iframe="https://evil.example.com/fn"))
        resolver, _ = wire(monkeypatch, server)
        with SS.local_only(server) as guard:
            session = resolver.open_session(f"https://{SHARE}/iX")
            with pytest.raises(PermanentError) as err:
                resolver.download_link(session, resolver.list(session)[0])
        assert guard.count == 0 and "地址异常" in str(err.value) and server.count() == 1


def test_dead_share_texts_and_page_rate_limit(monkeypatch):
    with SS.SiteServer() as server:
        server.add(SHARE, "/iGone", "<html>文件取消分享了</html>")
        server.add(SHARE, "/iNone", "<html>啊哦，你来晚了，该文件不存在</html>")
        server.add(SHARE, "/iBusy", "<html>请求过于频繁，请稍后再试</html>")
        resolver, _ = wire(monkeypatch, server)
        with SS.local_only(server) as guard:
            for path in ("/iGone", "/iNone"):
                with pytest.raises(PermanentError):
                    resolver.open_session(f"https://{SHARE}{path}")
            with pytest.raises(RateLimitedError):
                resolver.open_session(f"https://{SHARE}/iBusy")
        assert guard.count == 0 and server.count() == 3


def test_probe_size_from_content_range_range_probe_and_odd_status(monkeypatch):
    def head_empty(hit):
        if hit.method == "HEAD":
            return 200, {"Content-Type": "application/octet-stream"}, b""
        return 200, {"Content-Type": "application/octet-stream"}, b"\0" * 2048

    def head_503(hit):
        if hit.method == "HEAD":
            return 503, {"Content-Type": "text/plain"}, b""
        return 200, {"Content-Type": "application/octet-stream"}, b"\0" * 1024

    def head_503_empty(hit):
        if hit.method == "HEAD":
            return 503, {"Content-Type": "text/plain"}, b""
        return 200, {"Content-Type": "application/octet-stream"}, b""

    with SS.SiteServer() as server:
        direct_chain(server, "/i700", "700")
        server.add(NODE, "/file/t700", head_empty)
        direct_chain(server, "/i701", "701")
        server.add(NODE, "/file/t701", b"", status=206, headers={"Content-Range": "bytes 0-0/8192"})
        direct_chain(server, "/i702", "702")
        server.add(NODE, "/file/t702", head_503)
        direct_chain(server, "/i703", "703")
        server.add(NODE, "/file/t703", head_503_empty)
        resolver, seen = wire(monkeypatch, server, capture=True)
        with SS.local_only(server) as guard:
            sizes = {}
            for ident in ("700", "701", "702"):
                session = resolver.open_session(f"https://{SHARE}/i{ident}")
                sizes[ident] = resolver.download_link(session, resolver.list(session)[0]).size
            session = resolver.open_session(f"https://{SHARE}/i703")
            with pytest.raises(TransientError):
                resolver.download_link(session, resolver.list(session)[0])
        assert guard.count == 0
        assert sizes == {"700": 2048, "701": 8192, "702": 1024}
        ranged = [h for u, h in seen if u == f"https://{NODE}/file/t700" and h.get("Range") == "bytes=0-0"]
        assert len(ranged) == 1 and server.count() == 15


# --------------------------------------------------------------------------- 2026 down_p() page shape
# Observed on a live single-file password share: no iframe, an inline down_p() whose sign variable is
# declared empty and then reassigned, the ajax data uses 'sign': varName, and the POST url is the
# page's own endpoint (not ajaxm/ajaxfile.php).  These lock the parser fixes for that shape.
def down_p_html(sign="SIGNEDVALUE", file_id="12345678", endpoint="downabc.php"):
    return (
        '<html><head><title>文件</title></head><body>'
        '<div class="n">文件</div><div class="d">大小：172.0 K</div>'
        '<input type="text" id="pwd" class="passwdinput" placeholder="输入密码">'
        "<script>function down_p(){var kdns=1;var lanosso='';var isngis='';"
        "var isngis='" + sign + "';var pwd=document.getElementById('pwd').value;"
        "$.ajax({type:'post',url:'https://" + SHARE + "/" + endpoint + "?file=" + file_id + "',"
        "data:{'action':'downprocess','sign':isngis,'kd':kdns,'p':pwd},dataType:'json'});}"
        "</script></body></html>"
    )


def test_js_var_takes_the_last_nonempty_assignment():
    assert LZ.js_var("var isngis='';var isngis='REAL';", "isngis") == "REAL"
    assert LZ.js_var("var x='A';var x='';var x='B';", "x") == "B"
    assert LZ.js_var("var only='';", "only") is None
    assert LZ.js_var("var a='';var a='';", "a") is None
    assert LZ.js_var("var keep='V';", "keep") == "V"


def test_object_sign_resolves_the_variable_behind_the_data_field():
    html = down_p_html(sign="OBJSIGN")
    assert LZ.object_sign(html) == "OBJSIGN"
    assert LZ.object_sign("data:{'sign':isngis};var isngis='';") is None
    assert LZ.object_sign("<html>no sign field</html>") is None
    # a literal 'sign':'value' (not a variable) is not object_sign's job
    assert LZ.object_sign("data:{'sign':'LITERAL'};") is None


def test_ajax_url_follows_the_pages_own_downprocess_url():
    origin = f"https://{SHARE}"
    html = down_p_html(endpoint="downabc.php", file_id="12345678")
    assert LZ.ajax_url(html, origin, "12345678", True) == f"https://{SHARE}/downabc.php?file=12345678"
    # the explicit domain1/domain2 and ajaxm/ajaxfile anchors still win over the generic url
    anchored = "var domain1='https://d1.lanzou.com/ajaxm.php?file=9';" + html
    assert LZ.ajax_url(anchored, origin, "9", True) == "https://d1.lanzou.com/ajaxm.php?file=9"


def test_new_password_markers_gate_the_session(monkeypatch):
    with SS.SiteServer() as server:
        server.add(SHARE, "/iDP", down_p_html())
        resolver, _ = wire(monkeypatch, server)
        with SS.local_only(server) as guard:
            with pytest.raises(NetdiskPasswordRequired) as err:
                resolver.open_session(f"https://{SHARE}/iDP")
            assert "提取码" in str(err.value)
            session = resolver.open_session(f"https://{SHARE}/iDP", pwd="pdone")
            assert session.pwd == "pdone"
            assert resolver.list(session)[0].size == 176128
        assert guard.count == 0 and server.count() == 2


def test_down_p_chain_posts_reassigned_sign_to_the_pages_ajax(monkeypatch):
    with SS.SiteServer() as server:
        server.add(SHARE, "/iDP", down_p_html(sign="SIGNEDVALUE"))
        server.add_json(SHARE, "/downabc.php", {"zt": 1, "dom": f"https://{NODE}", "url": "tok"},
                        method="POST", query={"file": "12345678"})
        server.add(NODE, "/file/tok", b"\0" * 1024)
        resolver, _ = wire(monkeypatch, server)
        with SS.local_only(server) as guard:
            session = resolver.open_session(f"https://{SHARE}/iDP", pwd="pdone")
            link = resolver.download_link(session, resolver.list(session)[0])
        assert guard.count == 0 and link.size == 1024 and link.url == f"https://{NODE}/file/tok"
        post = [h for h in server.hits if h.method == "POST"][0]
        assert post.path == "/downabc.php"
        assert keys_of(post) == ["action", "sign", "p", "kd"]
        assert form_of(post) == {"action": "downprocess", "sign": "SIGNEDVALUE", "p": "pdone", "kd": "1"}