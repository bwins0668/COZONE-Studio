"""Fixed public protocols through actual owned helpers and an injected local wire."""
from __future__ import annotations

from contextlib import contextmanager
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
import threading
import time
from urllib.parse import parse_qs

import pytest

from cozone.core import media_transport as T
from cozone.core import public_source_session as S


def reply(handler, body=b"{}", *, status=200, headers=()):
    handler.send_response(status)
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Content-Type", "application/json")
    for key, value in headers:
        handler.send_header(key, value)
    handler.end_headers()
    handler.wfile.write(body)


@contextmanager
def owned_wire(monkeypatch, route):
    """Only tests inject a local numeric connection after the real nonce lease.

    URLs, policy validation, HTTP framing, actual processes/pipes and parent
    cleanup remain production. This is not evidence of public TLS execution.
    """
    seen = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args):
            pass

        def handle_request(self):
            count = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(count)
            seen.append((self.command, self.path, {k.lower(): v for k, v in self.headers.items()}, body))
            try:
                route(self)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

        do_GET = handle_request
        do_POST = handle_request

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.daemon_threads = True
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    root = Path(T.__file__).resolve().parents[2]
    code = (
        f"import sys,time,http.client\nsys.path.insert(0,{str(root)!r})\n"
        "from cozone.core import media_transport as t\n"
        "def resolve(host, port, allowed):\n"
        "    assert allowed, 'test transport requires consumed private nonce scope'\n"
        "    assert host in ('www.bilibili.com','api.bilibili.com','music.163.com')\n"
        "    return ['127.0.0.1']\n"
        "class Local(http.client.HTTPConnection):\n"
        "    def __init__(self,host,port,addresses,scheme,deadline,cancel,proxy):\n"
        "        assert addresses == ['127.0.0.1'] and scheme == 'https' and proxy is None\n"
        f"        super().__init__('127.0.0.1',{httpd.server_port},timeout=3)\n"
        "        self.response_class=t._http._Response\n"
        "        self.selected_ip='127.0.0.1'\n"
        "t._http._resolve=resolve\nt._http._PinnedConnection=Local\n"
        "raise SystemExit(t.worker_main())\n"
    )
    monkeypatch.setattr(T, "_worker_command", lambda: [sys.executable, "-I", "-B", "-X", "utf8", "-c", code])
    original = T._run_owned

    def run(request, **kwargs):
        kwargs["allow_loopback"] = True
        return original(request, **kwargs)

    monkeypatch.setattr(T, "_run_owned", run)
    try:
        yield seen
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(3)
        assert not thread.is_alive()


def bili_route(handler):
    if handler.path == "/":
        reply(handler, b"home", status=302,
              headers=(("Location", "/zh-Hans"), ("Set-Cookie", "b_nut=12345; Domain=.bilibili.com; Path=/; Secure"),
                       ("Set-Cookie", "SESSDATA=account_must_never_replay; Domain=.bilibili.com; Path=/")))
    elif handler.path == "/x/frontend/finger/spi":
        reply(handler, b'{"code":0,"data":{"b_3":"server_three","b_4":"server_four"}}')
    else:
        reply(handler, b'{"code":0,"data":{"result":[]}}')


def test_ctor_never_reads_profiles_files_or_starts_network(monkeypatch):
    monkeypatch.setattr(T, "_run_owned", lambda *_a, **_k: pytest.fail("construction must be inert"))
    monkeypatch.setattr(Path, "read_bytes", lambda *_a: pytest.fail("construction read a file"))
    assert S.BiliGuestSession()._state == []
    assert S.NetEasePublicSession() is not None


def test_actual_owned_bili_bootstrap_only_replays_server_visitor_cookies(monkeypatch):
    with owned_wire(monkeypatch, bili_route) as seen:
        session = S.BiliGuestSession()
        result = session.fetch("search", {"keyword": "公开音乐", "page_size": 3}, timeout=8)
        assert result.status == 200 and b'"result":[]' in result.body and not result.body_truncated
        assert "set-cookie" not in result.headers and "Cookie" not in result.headers
        assert len(seen) == 3
        cookie = seen[-1][2]["cookie"]
        assert set(cookie.split("; ")) == {"buvid3=server_three", "buvid4=server_four", "b_nut=12345"}
        assert all("authorization" not in item[2] and "SESSDATA" not in item[2].get("cookie", "") for item in seen)
        assert seen[0][1] == "/" and not any(item[1] == "/zh-Hans" for item in seen)
        assert seen[-1][2]["host"] == "api.bilibili.com"
        session.fetch("view", {"bvid": "BV1Mq4y1U7Lw"}, timeout=8)
        assert len(seen) == 4  # A successful RAM session does not bootstrap again.
        session.close()
        assert session._state == []
        with pytest.raises(T.MediaCancelled):
            session.fetch("view", {"bvid": "BV1Mq4y1U7Lw"})


@pytest.mark.parametrize("endpoint,params,path,expected", [
    ("search", {"s": "公共音乐", "limit": 3}, "/api/cloudsearch/pc",
     {"s": ["公共音乐"], "limit": ["3"], "type": ["1"], "offset": ["0"]}),
    ("detail", {"c": '[{"id":123}]'}, "/api/v3/song/detail", {"c": ['[{"id":123}]']}),
    ("player", {"ids": [123], "br": 320000}, "/api/song/enhance/player/url", {"ids": ["[123]"], "br": ["320000"]}),
    ("player_v1", {"ids": "[123]"}, "/api/song/enhance/player/url/v1",
     {"ids": ["[123]"], "level": ["standard"], "encodeType": ["mp3"]}),
])
def test_actual_owned_netease_is_fixed_short_public_form_without_any_cookie(
        monkeypatch, endpoint, params, path, expected):
    with owned_wire(monkeypatch, lambda h: reply(h, b'{"code":200}')) as seen:
        result = S.NetEasePublicSession().fetch(endpoint, params, timeout=5)
    assert result.body == b'{"code":200}' and result.status == 200
    assert len(seen) == 1
    method, actual_path, headers, raw = seen[0]
    assert method == "POST" and actual_path == path
    assert parse_qs(raw.decode("ascii")) == expected
    assert headers["content-type"] == "application/x-www-form-urlencoded"
    assert not {"cookie", "authorization", "proxy-authorization"} & set(headers)


@pytest.mark.parametrize("policy,endpoint,params", [
    ("evil", "search", {"keyword": "music"}), ("bilibili", "https://127.0.0.1/", {}),
    ("bilibili", "search", {"keyword": "x", "headers": {"Cookie": "SESSDATA=secret"}}),
    ("bilibili", "search", {"keyword": "x\r\nCookie: injected"}),
    ("bilibili", "search", {"keyword": "x", "page": True}),
    ("bilibili", "search", {"keyword": "x", "page_size": 31}),
    ("bilibili", "search", {"keyword": "x", "tids": 1}),
    ("bilibili", "search", {"keyword": "x", "tids": True}),
    ("bilibili", "search", {"keyword": "x", "platform": "mobile"}),
    ("bilibili", "playurl", {"bvid": "BV1Mq4y1U7Lw", "cid": 1, "fnval": 4048}),
    ("bilibili", "view", {"bvid": "https://evil.invalid/"}),
    ("netease_public", "search", {"s": "x", "cookie": "SESSDATA=secret"}),
    ("netease_public", "detail", {"c": '[{"id":1,"secret":"x"}]'}),
    ("netease_public", "player", {"ids": [True]}),
    ("netease_public", "player", {"ids": list(range(1, 12))}),
    ("netease_public", "player", {"ids": [1], "br": 999000}),
    ("netease_public", "player_v1", {"ids": [1], "level": "hires"}),
    ("netease_public", "search", {"s": "x", "type": 1000}),
])
def test_policy_rejects_unbounded_or_nonpublic_catalogue_parameters_before_spawn(monkeypatch, policy, endpoint, params):
    monkeypatch.setattr(T, "_run_owned", lambda *_a, **_k: pytest.fail("invalid policy spawned a worker"))
    with pytest.raises(S.PublicSourceSessionError):
        S._spec(policy, endpoint, params)


def test_host_only_cookies_do_not_cross_www_api_and_auth_cookie_is_ignored():
    headers = Message()
    headers.add_header("Set-Cookie", "b_nut=12345; Path=/")
    headers.add_header("Set-Cookie", "buvid3=evil; Domain=evil.invalid; Path=/")
    headers.add_header("Set-Cookie", "SESSDATA=must_not_load; Domain=.bilibili.com; Path=/")
    state = S._merge_cookies([], type("Response", (), {"headers": headers})(), "https://www.bilibili.com/")
    assert len(state) == 1 and state[0]["host_only"] and state[0]["domain"] == "www.bilibili.com"
    policy = {"policy": "bilibili", "state": state, "url": "https://api.bilibili.com/x/frontend/finger/spi"}
    assert "Cookie" not in S.worker_headers(policy, policy["url"])


@pytest.mark.parametrize("home_cookies", [
    (("Set-Cookie", "b_nut=12345; Domain=.bilibili.com; Path=/"),),
    (("Set-Cookie", "buvid3=www_only; Path=/"), ("Set-Cookie", "buvid4=www_only; Path=/")),
])
def test_partial_or_host_only_home_state_requires_real_fingerprint_bootstrap(monkeypatch, home_cookies):
    def route(handler):
        if handler.path == "/":
            reply(handler, b"home", status=302, headers=home_cookies)
        else:
            bili_route(handler)
    with owned_wire(monkeypatch, route) as seen:
        session = S.BiliGuestSession()
        session.fetch("home", timeout=5)
        assert session._state and not S._ready(session._state)
        session.fetch("search", {"keyword": "music"}, timeout=8)
        assert [row[1].split("?")[0] for row in seen] == ["/", "/", "/x/frontend/finger/spi",
                                                          "/x/web-interface/search/type"]
        assert S._ready(session._state)


def test_explicit_api_cookie_domain_is_valid_but_not_sent_back_to_www():
    headers = Message()
    headers.add_header("Set-Cookie", "buvid3=server_api; Domain=api.bilibili.com; Path=/")
    state = S._merge_cookies([], type("Response", (), {"headers": headers})(),
                             "https://api.bilibili.com/x/frontend/finger/spi")
    assert S._state(state) == state and len(state) == 1
    url = "https://api.bilibili.com/x/frontend/finger/spi"
    policy = {"policy": "bilibili", "state": state, "url": url}
    assert S.worker_headers(policy, url)["Cookie"] == "buvid3=server_api"
    policy["url"] = "https://www.bilibili.com/"
    assert "Cookie" not in S.worker_headers(policy, policy["url"])


def test_missing_path_at_api_endpoint_cannot_be_expanded_to_root_cookie():
    headers = Message()
    headers.add_header("Set-Cookie", "buvid3=narrow_default; Domain=.bilibili.com")
    headers.add_header("Set-Cookie", "b_nut=invalid_domain; Domain=..bilibili.com; Path=/")
    state = S._merge_cookies([], type("Response", (), {"headers": headers})(),
                             "https://api.bilibili.com/x/frontend/finger/spi")
    assert state == []


def test_fixed_music_partition_and_optional_pc_parameter_are_bounded():
    url, method, body = S._spec("bilibili", "search", {"keyword": "公开音乐", "tids": 3, "platform": "pc"})
    assert "tids=3" in url and "platform=pc" in url and method == "GET" and body is None


def test_bad_proxy_is_safe_error_before_owned_worker(monkeypatch):
    monkeypatch.setattr(T, "_run_owned", lambda *_a, **_k: pytest.fail("invalid proxy spawned helper"))
    with pytest.raises(S.PublicSourceSessionError, match="代理配置"):
        S.NetEasePublicSession().fetch("search", {"s": "music"}, proxy="socks5://127.0.0.1:1")


@pytest.mark.parametrize("operation,field", [("probe", "public_session"), ("download", "public_session"),
                                            ("metadata", "_public_policy")])
def test_actual_worker_rechecks_policy_before_dns_or_any_download_file(monkeypatch, operation, field):
    with owned_wire(monkeypatch, lambda h: reply(h)) as seen:
        request = {"operation": operation, "url": "https://www.bilibili.com/", "referer": "",
                   "max_bytes": 4096, "io_timeout": 1, "proxy": None,
                   field: {"policy": "bilibili", "endpoint": "home", "params": {}, "state": []}}
        with pytest.raises(T.MediaTransportError):
            T._run_owned(request, deadline=time.monotonic() + 5)
        assert seen == []


@pytest.mark.parametrize("bad", ["SESSDATA", "bili_jct", "DedeUserID", "sid", "Authorization"])
def test_actual_worker_rejects_account_state_before_contact(monkeypatch, bad):
    with owned_wire(monkeypatch, lambda h: reply(h)) as seen:
        request = {"operation": "metadata", "url": "https://www.bilibili.com/", "referer": "",
                   "max_bytes": 4096, "io_timeout": 1, "proxy": None,
                   "public_session": {"policy": "bilibili", "endpoint": "home", "params": {},
                                      "state": [{"name": bad, "value": "must_not_send", "domain": "bilibili.com",
                                                 "host_only": False, "expires": time.time() + 10}]}}
        with pytest.raises(T.MediaTransportError):
            T._run_owned(request, deadline=time.monotonic() + 5)
        assert seen == []


@pytest.mark.parametrize("location", ["https://evil.invalid/search", "http://api.bilibili.com/x/web-interface/view",
                                     "https://api.bilibili.com/x/web-interface/view?bvid=BV1Mq4y1U7Lw"])
def test_real_worker_refuses_redirect_before_sending_state_or_post_body_elsewhere(monkeypatch, location):
    def route(handler):
        if "search/type" in handler.path:
            reply(handler, status=302, headers=(("Location", location),))
        else:
            bili_route(handler)
    with owned_wire(monkeypatch, route) as seen:
        session = S.BiliGuestSession()
        with pytest.raises(S.PublicSourceSessionError):
            session.fetch("search", {"keyword": "music"}, timeout=8)
        assert len(seen) == 3 and session._state == []


def test_netease_redirect_never_forwards_post_body_to_a_different_endpoint(monkeypatch):
    def route(handler):
        reply(handler, status=307, headers=(("Location", "https://evil.invalid/"),))
    with owned_wire(monkeypatch, route) as seen:
        with pytest.raises(S.PublicSourceSessionError):
            S.NetEasePublicSession().fetch("search", {"s": "music"}, timeout=5)
        assert len(seen) == 1


def test_bootstrap_failure_does_not_commit_half_initialized_state(monkeypatch):
    def route(handler):
        if "finger/spi" in handler.path:
            reply(handler, b'{"code":false,"data":{"b_3":"bad","b_4":"bad"}}')
        else:
            bili_route(handler)
    with owned_wire(monkeypatch, route) as seen:
        session = S.BiliGuestSession()
        with pytest.raises(S.PublicSourceSessionError):
            session.fetch("search", {"keyword": "music"}, timeout=5)
        assert len(seen) == 2 and session._state == []


def test_one_total_deadline_covers_bootstrap_and_target(monkeypatch):
    def route(handler):
        time.sleep(.3)
        bili_route(handler)
    with owned_wire(monkeypatch, route) as seen:
        started = time.monotonic()
        with pytest.raises(S.PublicSourceSessionError):
            S.BiliGuestSession().fetch("search", {"keyword": "music"}, timeout=.45)
        assert time.monotonic() - started < 2 and len(seen) <= 2


def test_cancel_interrupts_owned_helper_and_does_not_retain_state(monkeypatch):
    cancel = threading.Event()
    timer = threading.Timer(.15, cancel.set)
    def route(handler):
        time.sleep(.8)
        bili_route(handler)
    with owned_wire(monkeypatch, route):
        session = S.BiliGuestSession()
        started = time.monotonic()
        timer.start()
        try:
            with pytest.raises(T.MediaCancelled):
                session.fetch("search", {"keyword": "music"}, cancel=cancel, timeout=5)
        finally:
            timer.cancel()
            timer.join(2)
        assert time.monotonic() - started < 2 and session._state == []
