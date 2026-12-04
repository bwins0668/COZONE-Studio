"""v0.12: a network that is down keeps its original text (offline; started from a v0.12 planning probe).

The real ``worker.run_worker`` runs a B站 / 抖音 / 微博 / 小红书 profile (and a 抖音 single work) while this test's own
patches refuse every name lookup and every connection off this machine (``socket.getaddrinfo`` raises ``getaddrinfo
failed``; ``requests`` raises the ``NameResolutionError`` text urllib3 gives).  The tests own these patches, so the
suite's network guard never sees an attempt.

Checked: one ``error`` event, whose text still carries the network error (``errors.is_network_down`` is true - v0.11:
抖音 kept only 「网络错误 ConnectionError」); never rate limited (v0.11: B站 said 「B站风控暂时拦截了投稿列表请求」,
cooled the platform down and dropped the visitor identity it had); no 「获取中断」 and no listing marker (a network
that is down is no gap of the listing).  The end-to-end wait for the network (the worker's ``refine_kind`` and the
scheduler's gate) is tested at integration.
"""
from __future__ import annotations

import io
import json
import socket
import time
from urllib.parse import urlsplit

import pytest
import requests

from cozone.core import errors as E
from cozone.core import visitor
from cozone.core.events import PREFIX, Emitter
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.worker import run_worker
from cozone.engines import base, common

DNS = ("HTTPSConnectionPool(host='{host}', port=443): Max retries exceeded with url: / (Caused by "
       "NameResolutionError(\"<urllib3.connection.HTTPSConnection object at 0x0000>: Failed to resolve '{host}' "
       "([Errno 11001] getaddrinfo failed)\"))")
LOOPBACK = ("127.0.0.1", "::1", "localhost")

PROFILES = {
    "bilibili": "https://space.bilibili.com/528182630",
    "douyin": "https://www.douyin.com/user/MS4wLjABAAAAexample",
    "weibo": "https://weibo.com/u/1669879400",
    "xiaohongshu": "https://www.xiaohongshu.com/user/profile/6537bf67000000000400a948?xsec_token=ABuser=&xsec_source=pc_note",
}


@pytest.fixture
def network_down(monkeypatch, og_tmp):
    """Every name lookup and connection off this machine fails like a network that is down; every requests call
    raises the ``ConnectionError`` (``NameResolutionError`` inside) it gives then.  Returns the hosts asked for."""
    asked: list[str] = []

    def request(self, method, url, *a, **k):
        host = urlsplit(url).hostname or ""
        asked.append(host)
        raise requests.exceptions.ConnectionError(DNS.format(host=host))

    def getaddrinfo(host, *a, **k):
        if str(host) not in LOOPBACK:
            raise socket.gaierror(11001, "getaddrinfo failed")
        return real_getaddrinfo(host, *a, **k)

    def connect(self, address):
        host = address[0] if isinstance(address, tuple) and address else None
        if host is not None and str(host) not in LOOPBACK:
            raise OSError(10065, "[WinError 10065] 套接字操作尝试一个无法连接的主机。")
        return real_connect(self, address)

    real_getaddrinfo, real_connect = socket.getaddrinfo, socket.socket.connect
    monkeypatch.setattr(requests.Session, "request", request)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(time, "sleep", lambda s: None)            # the engines' retry pauses
    monkeypatch.setenv("OG_FORCE_LITE", "1")                      # no hidden browser (抖音 / 小红书)
    monkeypatch.setenv("OG_DY_SERVICE", "0")
    monkeypatch.setattr(base, "DRY_RUN", False)
    return asked


@pytest.fixture
def kept_identity(og_tmp, monkeypatch):
    """A B站 visitor identity kept from an earlier task (core/visitor.py): risk control would make the engine forget
    it; ``forgets`` records every ``visitor.forget``."""
    monkeypatch.setenv("APPDATA", str(og_tmp / "appdata"))
    monkeypatch.setenv("OG_VISITOR", "1")
    visitor._reset_for_tests()
    s = requests.Session()
    for k, v in {"buvid3": "KEPT-B3infoc", "buvid4": "KEPT-B4", "b_nut": "1780000000", "_uuid": "U-1infoc",
                 "buvid_fp": "f" * 32, "bili_ticket": "TICKET-KEPT",
                 "bili_ticket_expires": str(int(time.time() + 2 * 86400))}.items():
        s.cookies.set(k, v, domain=".bilibili.com", path="/")
    assert visitor.remember(s, "bilibili") > 0
    forgets: list = []
    real_forget = visitor.forget
    monkeypatch.setattr(visitor, "forget", lambda *a, **k: forgets.append(a) or real_forget(*a, **k))
    yield forgets
    visitor._reset_for_tests()


def _run(platform: str, url: str, out, kind: str = "profile") -> tuple[list[dict], list[dict]]:
    """The real worker; returns (error events, log events)."""
    buf = io.StringIO()
    em = Emitter(stream=buf)
    spec = TaskSpec(url=url, platform=platform, kind=kind, out_dir=str(out),
                    options=TaskOptions(stop_on_existing=3, sleep=0.0, timeout=2.0))
    run_worker(spec, em)
    events = [json.loads(line[len(PREFIX):]) for line in buf.getvalue().splitlines() if line.startswith(PREFIX)]
    return [e for e in events if e.get("t") == "error"], [e for e in events if e.get("t") == "log"]


def _no_gap(out) -> None:
    assert not list(out.rglob(common.INCOMPLETE_FILE)), "a network that is down is no gap of the listing"


@pytest.mark.parametrize("platform", sorted(PROFILES))
def test_a_profile_says_the_network_is_down(network_down, kept_identity, og_tmp, platform):
    errors, logs = _run(platform, PROFILES[platform], og_tmp / "out")
    assert len(errors) == 1, errors
    ev = errors[0]
    assert E.is_network_down(ev["msg"]), ev["msg"]
    assert "getaddrinfo failed" in ev["msg"] or "NameResolutionError" in ev["msg"]
    assert ev["kind"] != "rate_limited" and not ev["need_login"] and not ev.get("need_verify"), ev
    assert ev["kind"] in ("local", "transient")
    assert not any("获取中断" in e["msg"] for e in logs)
    assert network_down, "the engine really tried the network"
    _no_gap(og_tmp / "out")
    if platform == "bilibili":
        assert "风控" not in ev["msg"]
        assert kept_identity == [], "visitor.forget: the kept identity is no reason of a network that is down"
        assert (og_tmp / "appdata" / "COZONE" / "visitor" / "bilibili.json").exists()


def test_a_douyin_single_work_keeps_the_network_text(network_down, og_tmp):
    """dy_sign.share_detail kept only 「网络错误 ConnectionError」 (the original text was dropped)."""
    errors, _ = _run("douyin", "https://www.douyin.com/video/7300000000000000000", og_tmp / "out", kind="single")
    assert len(errors) == 1 and E.is_network_down(errors[0]["msg"]), errors
    assert errors[0]["kind"] != "rate_limited"


def test_dy_client_keeps_the_original_text(network_down):
    """The pure-Python client's own errors: the text of the request error survives (the signed query is cut)."""
    from cozone.engines.dy_sign import DyClient

    cl = DyClient()
    with pytest.raises(RuntimeError) as ei:
        cl.get_json("/aweme/v1/web/aweme/post/", {"sec_user_id": "x"}, retries=2)
    text = str(ei.value)
    assert text.startswith("抖音接口请求失败: 网络错误 ConnectionError:") and E.is_network_down(text)
    assert isinstance(ei.value.__cause__, requests.exceptions.ConnectionError)
    with pytest.raises(RuntimeError) as ei:
        cl.share_detail("7300000000000000000", retries=1)
    assert E.is_network_down(str(ei.value))
    from cozone.engines.douyin_engine import _listing_error

    err = _listing_error(RuntimeError(text))
    assert isinstance(err, E.NetworkDownError) and err.local == "net" and "getaddrinfo failed" in str(err)


def test_weibo_one_source_down_is_no_incomplete_listing(network_down, og_tmp, monkeypatch):
    """微博 lists two anonymous sources; one failing on its first page used to be recorded as 「只按另一个来源下载，列表
    不完整」 (a gap).  A network that is down ends the task instead (as this machine's problem)."""
    from cozone.engines import weibo_engine as WBE

    eng = WBE.WeiboEngine()
    eng.em = Emitter(io.StringIO())

    def broken():
        raise requests.exceptions.ConnectionError(DNS.format(host="weibo.com"))
        yield                                   # (a generator that fails on its first item)

    with pytest.raises(E.NetworkDownError):
        list(eng._first_page_tolerant(broken(), "视频瀑布流"))
    assert not getattr(eng, "_source_errors", [])
    eng._source_errors = [("图片墙", requests.exceptions.ConnectionError(DNS.format(host="weibo.com")))]
    with pytest.raises(E.NetworkDownError):
        eng._one_source_failed(og_tmp / "weibo" / "x", 3)
    assert not (og_tmp / "weibo" / "x" / common.INCOMPLETE_FILE).exists()
