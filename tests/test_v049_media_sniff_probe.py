"""v0.49 P5 媒体嗅探 probe/排序：注入 fetch 单测 + 本地 fixture 集成（禁网，127.0.0.1）。

probe 只是观察事实，不是传输判定；DRM/live 标记拒绝；排序时长优先、小/短归预览组。
"""
from __future__ import annotations

import pytest

from cozone.core import media_sniff_probe as MP
from tests.site_server import SiteServer, local_only, rewrite_transport

HOST = "media.example.test"


def stub_fetch(table):
    """table: list of (method, url_suffix, FetchReply) matched in order; Range GET distinguished."""
    calls = []

    def fetch(method, url, *, headers=None, range_header=None):
        calls.append((method, url, range_header))
        for m, suffix, reply in table:
            if m == method and url.endswith(suffix):
                if range_header and "Range" not in reply.headers and reply.status == 200:
                    # a Range request answered with a full 200 body: no Content-Range
                    return reply
                return reply
        return MP.FetchReply(404, {}, b"", url)

    fetch.calls = calls
    return fetch


def reply(status=200, headers=None, body=b"", url=f"https://{HOST}/x"):
    return MP.FetchReply(status, headers or {}, body, url)


# ---------------------------------------------------------------- direct file sizing
def test_head_content_length_sizes_the_file():
    fetch = stub_fetch([("HEAD", "/v.mp4", reply(headers={"Content-Length": "12345",
                                                         "Content-Type": "video/mp4"}))])
    info = MP.probe(f"https://{HOST}/v.mp4", "video", fetch=fetch)
    assert info.size_bytes == 12345 and not info.estimated and not info.failed


def test_range_fallback_only_trusts_content_range():
    fetch = stub_fetch([
        ("HEAD", "/v.mp4", reply(headers={"Content-Type": "video/mp4"})),
        ("GET", "/v.mp4", reply(status=206, headers={"Content-Range": "bytes 0-0/99999",
                                                     "Content-Type": "video/mp4"}, body=b"x")),
    ])
    info = MP.probe(f"https://{HOST}/v.mp4", "video", fetch=fetch)
    assert info.size_bytes == 99999
    assert fetch.calls[-1][2] == "bytes=0-0"


def test_full_body_200_is_not_a_size():
    fetch = stub_fetch([
        ("HEAD", "/v.mp4", reply(headers={"Content-Type": "video/mp4"})),
        ("GET", "/v.mp4", reply(status=200, headers={"Content-Type": "video/mp4"}, body=b"x" * 5000)),
    ])
    assert MP.probe(f"https://{HOST}/v.mp4", "video", fetch=fetch).size_bytes is None


def test_html_response_is_untrusted():
    fetch = stub_fetch([("HEAD", "/v.mp4", reply(headers={"Content-Type": "text/html",
                                                          "Content-Length": "500"}))])
    assert MP.probe(f"https://{HOST}/v.mp4", "video", fetch=fetch).size_bytes is None


def test_dead_status_fails():
    fetch = stub_fetch([("HEAD", "/v.mp4", reply(status=403))])
    assert MP.probe(f"https://{HOST}/v.mp4", "video", fetch=fetch).failed


# ---------------------------------------------------------------- HLS
MEDIA_PLAYLIST = ("#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXT-X-VERSION:3\n"
                  "#EXTINF:4.0,\nseg0.ts\n#EXTINF:4.0,\nseg1.ts\n#EXTINF:2.5,\nseg2.ts\n"
                  "#EXT-X-ENDLIST\n")
MASTER = ("#EXTM3U\n"
          '#EXT-X-STREAM-INF:BANDWIDTH=1000000,RESOLUTION=640x360\nlow.m3u8\n'
          '#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080\nhigh.m3u8\n')


def test_media_playlist_duration_and_segment_estimate():
    fetch = stub_fetch([
        ("GET", "/index.m3u8", reply(headers={"Content-Type": "application/vnd.apple.mpegurl"},
                                     body=MEDIA_PLAYLIST.encode(), url=f"https://{HOST}/index.m3u8")),
        ("GET", "/seg0.ts", reply(status=206, headers={"Content-Range": "bytes 0-0/1000"}, body=b"x")),
    ])
    info = MP.probe(f"https://{HOST}/index.m3u8", "hls", fetch=fetch)
    assert info.duration == pytest.approx(10.5)
    assert info.size_bytes == 3000 and info.estimated
    assert not info.live and not info.drm


def test_master_picks_max_bandwidth_variant():
    fetch = stub_fetch([
        ("GET", "/master.m3u8", reply(body=MASTER.encode(), url=f"https://{HOST}/master.m3u8")),
        ("GET", "/high.m3u8", reply(body=MEDIA_PLAYLIST.encode(), url=f"https://{HOST}/high.m3u8")),
    ])
    info = MP.probe(f"https://{HOST}/master.m3u8", "hls", fetch=fetch)
    assert info.height == 1080  # short side of 1920x1080
    assert info.duration == pytest.approx(10.5)
    assert info.size_bytes == int(5000000 * 10.5 / 8) and info.estimated
    assert not any("low.m3u8" in c[1] for c in fetch.calls)


def test_live_playlist_flagged():
    live = MEDIA_PLAYLIST.replace("#EXT-X-ENDLIST\n", "")
    fetch = stub_fetch([("GET", "/live.m3u8", reply(body=live.encode(), url=f"https://{HOST}/live.m3u8"))])
    assert MP.probe(f"https://{HOST}/live.m3u8", "hls", fetch=fetch).live


@pytest.mark.parametrize("key_line", [
    '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="k"',
    '#EXT-X-KEY:METHOD=AES-128,URI="k",KEYFORMAT="urn:uuid:edef8ba9"',
    '#EXT-X-KEY:METHOD=AES-128,URI="skd://k"',
])
def test_drm_keys_flagged(key_line):
    body = "#EXTM3U\n" + key_line + "\n#EXTINF:4.0,\nseg0.ts\n#EXT-X-ENDLIST\n"
    fetch = stub_fetch([("GET", "/drm.m3u8", reply(body=body.encode(), url=f"https://{HOST}/drm.m3u8"))])
    assert MP.probe(f"https://{HOST}/drm.m3u8", "hls", fetch=fetch).drm


def test_aes128_identity_is_not_drm():
    body = ('#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="k.bin"\n#EXTINF:4.0,\nseg0.ts\n'
            '#EXT-X-ENDLIST\n')
    fetch = stub_fetch([
        ("GET", "/enc.m3u8", reply(body=body.encode(), url=f"https://{HOST}/enc.m3u8")),
        ("GET", "/seg0.ts", reply(status=206, headers={"Content-Range": "bytes 0-0/100"}, body=b"x")),
    ])
    info = MP.probe(f"https://{HOST}/enc.m3u8", "hls", fetch=fetch)
    assert not info.drm and info.duration == pytest.approx(4.0)


def test_non_playlist_fails():
    fetch = stub_fetch([("GET", "/page.m3u8", reply(headers={"Content-Type": "text/html"}, body=b"<html>"))])
    assert MP.probe(f"https://{HOST}/page.m3u8", "hls", fetch=fetch).failed


# ---------------------------------------------------------------- ranking
def test_weight_duration_dominates_size():
    assert MP.weight(10.0, 1) > MP.weight(0.0, 10 ** 9)  # 10s outweighs 1GB
    assert MP.weight(None, 500) == 500


@pytest.mark.parametrize("duration,size,preview", [
    (10.0, 10 ** 9, True), (30.0, 10 ** 9, False), (None, 1024, True),
    (None, 3 * 1024 * 1024, False), (None, None, False), (120.0, 1024, False),
])
def test_is_preview(duration, size, preview):
    assert MP.is_preview(duration, size) is preview


def test_rank_splits_previews_and_recommends_top():
    items = [
        ("https://x/short.mp4", "video", MP.ProbeInfo(duration=5.0, size_bytes=10 ** 8)),
        ("https://x/main.mp4", "video", MP.ProbeInfo(duration=120.0, size_bytes=10 ** 8)),
        ("https://x/long.mp4", "video", MP.ProbeInfo(duration=3600.0, size_bytes=10 ** 6)),
        ("https://x/tiny.mp4", "video", MP.ProbeInfo(size_bytes=1024)),
        ("https://x/drm.m3u8", "hls", MP.ProbeInfo(drm=True)),
    ]
    main, previews = MP.rank(items)
    assert [i.url for i in main] == ["https://x/long.mp4", "https://x/main.mp4"]
    assert main[0].recommended and not main[1].recommended
    assert {i.url for i in previews} == {"https://x/short.mp4", "https://x/tiny.mp4"}
    assert all(not item.probe.drm for item in main + previews)


# ---------------------------------------------------------------- integration over local fixtures
def test_default_fetcher_over_local_server(monkeypatch):
    with SiteServer() as server:
        rewrite_transport(monkeypatch, server, [HOST])
        server.add(HOST, "/v.mp4", b"x" * 4096, content_type="video/mp4")
        server.add(HOST, "/index.m3u8", MEDIA_PLAYLIST, content_type="application/vnd.apple.mpegurl")
        for i in range(3):
            server.add(HOST, f"/seg{i}.ts", b"y" * 1000, content_type="video/mp2t")
        fetch = MP.default_fetcher(timeout=5)
        with local_only(server) as guard:
            file_info = MP.probe(f"https://{HOST}/v.mp4", "video", fetch=fetch)
            hls_info = MP.probe(f"https://{HOST}/index.m3u8", "hls", fetch=fetch)
        assert guard.count == 0
        assert file_info.size_bytes == 4096
        assert hls_info.duration == pytest.approx(10.5)
        assert hls_info.size_bytes == 3000 and hls_info.estimated

# ---------------------------------------------------------------- probe_candidates + controller wiring
def test_probe_candidates_fills_sizes_and_ranks(monkeypatch):
    from cozone.core.media_discovery import make_candidate
    fetch = stub_fetch([
        ("HEAD", "/main.mp4", reply(headers={"Content-Length": "99999999", "Content-Type": "video/mp4"})),
        ("HEAD", "/short.mp4", reply(headers={"Content-Length": "1000", "Content-Type": "video/mp4"})),
    ])
    monkeypatch.setattr(MP, "default_fetcher", lambda **kw: fetch)
    cands = [make_candidate(f"https://{HOST}/short.mp4", kind="video"),
             make_candidate(f"https://{HOST}/main.mp4", kind="video")]
    out = MP.probe_candidates(cands)
    assert [c.url for c in out] == [f"https://{HOST}/main.mp4", f"https://{HOST}/short.mp4"]
    assert out[0].size_bytes == 99999999 and out[1].size_bytes == 1000


def test_probe_candidates_duration_dominates(monkeypatch):
    from cozone.core.media_discovery import make_candidate
    long_playlist = "#EXTM3U\n#EXTINF:120.0,\nseg0.ts\n#EXT-X-ENDLIST\n"
    fetch = stub_fetch([
        ("GET", "/long.m3u8", reply(body=long_playlist.encode(), url=f"https://{HOST}/long.m3u8")),
        ("GET", "/seg0.ts", reply(status=206, headers={"Content-Range": "bytes 0-0/100"}, body=b"x")),
        ("HEAD", "/big.mp4", reply(headers={"Content-Length": "999999999", "Content-Type": "video/mp4"})),
    ])
    monkeypatch.setattr(MP, "default_fetcher", lambda **kw: fetch)
    cands = [make_candidate(f"https://{HOST}/big.mp4", kind="video"),
             make_candidate(f"https://{HOST}/long.m3u8", kind="hls")]
    out = MP.probe_candidates(cands)
    assert out[0].url.endswith("long.m3u8")  # 120s duration outweighs 1GB size
    assert out[0].duration == pytest.approx(120.0)


def test_controller_probe_sizes_republishes(monkeypatch):
    from cozone.core.media_discovery import make_candidate
    from cozone.gui.media_capture_controller import MediaCaptureController
    fetch = stub_fetch([
        ("HEAD", "/a.mp4", reply(headers={"Content-Length": "5000", "Content-Type": "video/mp4"})),
        ("HEAD", "/b.mp4", reply(headers={"Content-Length": "9000", "Content-Type": "video/mp4"})),
    ])
    monkeypatch.setattr(MP, "default_fetcher", lambda **kw: fetch)
    controller = MediaCaptureController()
    controller._candidates = (make_candidate(f"https://{HOST}/a.mp4", kind="video"),
                              make_candidate(f"https://{HOST}/b.mp4", kind="video"))
    seen = []
    controller.candidates_changed.connect(lambda c: seen.append(c))
    controller.probe_sizes()
    assert seen and seen[-1][0].url.endswith("b.mp4")
    assert seen[-1][0].size_bytes == 9000
    controller.close()
