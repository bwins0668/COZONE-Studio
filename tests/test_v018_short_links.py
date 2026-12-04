"""v0.18 short-link requests stay on known share endpoints; all transport is loopback or mocked."""
import io
from urllib.parse import quote

import pytest

from cozone.core import router, worker
from cozone.core.events import Emitter, parse_line
from cozone.core.models import TaskSpec
from tests.site_server import SiteServer, local_only, rewrite_transport


@pytest.mark.parametrize("source,target", [
    ("https://t.cn/a", "https://www.instagram.com/p/AbCdEfGhI/"),
    ("https://t.cn/a", "https://www.instagram.com/share/AbCdEfGhI/"),
    ("https://b23.tv/a", "https://www.bilibili.com/video/BV1xx411c7mD"),
    ("https://vm.tiktok.com/a", "https://www.tiktok.com/@alice/video/123"),
    ("https://v.douyin.com/a", "https://www.douyin.com/video/123"),
    ("https://t.co/a", "https://www.facebook.com/alice"),
    ("https://t.cn/a", "https://unknown.example/post/1"),
])
def test_only_the_share_endpoint_is_requested(monkeypatch, source, target):
    from urllib.parse import urlsplit

    host = urlsplit(source).hostname
    with SiteServer() as server:
        server.add(host, "/a", status=302, headers={"Location": target})
        rewrite_transport(monkeypatch, server, [host])
        with local_only(server):
            assert router.resolve_short(source) == target
        assert [(h.host, h.path) for h in server.hits] == [(host, "/a")]
        assert not server.misses


def test_meta_refresh_closes_the_stream_and_stops_before_content(monkeypatch):
    with SiteServer() as server:
        server.add("t.cn", "/a", '<meta http-equiv="refresh" content="0; url=https://x.com/alice/status/1">')
        rewrite_transport(monkeypatch, server, ["t.cn"])
        with local_only(server):
            assert router.resolve_short("https://t.cn/a") == "https://x.com/alice/status/1"
        assert server.count("t.cn", "/a") == 1


def test_hop_limit_and_loop_are_bounded(monkeypatch):
    with SiteServer() as server:
        for i in range(10):
            server.add("t.cn", f"/{i}", status=302, headers={"Location": f"/{i + 1}"})
        server.add("t.cn", "/loop", status=302, headers={"Location": "/loop"})
        rewrite_transport(monkeypatch, server, ["t.cn"])
        with local_only(server):
            assert router.resolve_short("https://t.cn/0") == "https://t.cn/8"
            assert router.resolve_short("https://t.cn/loop") == "https://t.cn/loop"
        assert len(server.hits) == 9


def test_sinaurl_is_unwrapped_without_a_request(monkeypatch):
    import requests

    target = "https://www.instagram.com/p/AbCdEfGhI/"
    source = "https://weibo.cn/sinaurl?u=" + quote(target, safe="")
    monkeypatch.setattr(requests, "get", lambda *a, **k: pytest.fail("offline wrapper requested"))
    assert router.unwrap_share_url(source) == target
    assert router.resolve_short(source) == target
    for bad in ("javascript:alert(1)", "file:///etc/passwd", "https://user:pass@example.com/a"):
        source = "https://weibo.cn/sinaurl?u=" + quote(bad, safe="")
        assert router.unwrap_share_url(source) == source


def test_worker_never_constructs_an_engine_with_a_foreign_platform_identity(monkeypatch, og_tmp):
    import cozone.engines as engines

    monkeypatch.setattr(worker, "resolve_short", lambda *a: "https://www.instagram.com/p/AbCdEfGhI/")
    monkeypatch.setattr(engines, "get_engine", lambda *a: pytest.fail("foreign engine constructed"))
    spec = TaskSpec("https://t.cn/a", "weibo", "short", str(og_tmp), cookies={"file": "synthetic-cookie.txt"})
    output = io.StringIO()
    worker.run_worker(spec, Emitter(output))
    events = [parse_line(line) for line in output.getvalue().splitlines()]
    errors = [e for e in events if e and e["t"] == "error"]
    assert len(errors) == 1 and errors[0]["kind"] == "permanent"
    assert errors[0]["msg"] == ("这个短链接指向 Instagram 的内容，请直接粘贴展开后的链接："
                                "https://www.instagram.com/p/AbCdEfGhI/")
    assert spec.platform == "weibo" and spec.cookies == {"file": "synthetic-cookie.txt"}
