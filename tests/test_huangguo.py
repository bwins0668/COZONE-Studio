"""huangguoai 站点解析器：match/resolve_playlist/run（本地 fixture，禁网）。"""
from __future__ import annotations

import io

import pytest

from cozone.core.events import Emitter
from cozone.core.models import TaskOptions, TaskSpec
from cozone.engines import huangguo
from tests.site_server import SiteServer, add_hls, ffmpeg_exe


def test_match_parses_id_and_ep():
    assert huangguo.match("https://huangguoai.com/video/4808/").group("id") == "4808"
    assert huangguo.match("https://huangguoai.com/video/4808/").group("ep") is None
    m = huangguo.match("https://www.huangguoai.com/video/4808/ep-2/")
    assert m.group("id") == "4808" and m.group("ep") == "2"
    assert huangguo.match("https://huangguoai.com/static/x.png") is None
    assert huangguo.match("https://example.com/video/4808/") is None


def test_resolve_playlist_reads_playback_api(monkeypatch):
    with SiteServer() as server:
        server.add_json("hg.test", "/api/videos/4808/episodes/1/playback",
                        {"data": {"title": "第1集", "streams": {"main": "https://cdn.test/x.m3u8"}}},
                        method="POST")
        monkeypatch.setattr(huangguo, "_API", server.url("hg.test", "/api/videos/{id}/episodes/{ep}/playback"))
        title, main = huangguo.resolve_playlist("https://huangguoai.com/video/4808/")
        assert title == "第1集" and main == "https://cdn.test/x.m3u8"


def test_resolve_playlist_missing_source_raises(monkeypatch):
    from cozone.core.errors import PermanentError
    with SiteServer() as server:
        server.add_json("hg.test", "/api/videos/4808/episodes/1/playback",
                        {"data": {"title": "第1集", "streams": {"main": ""}}}, method="POST")
        monkeypatch.setattr(huangguo, "_API", server.url("hg.test", "/api/videos/{id}/episodes/{ep}/playback"))
        with pytest.raises(PermanentError):
            huangguo.resolve_playlist("https://huangguoai.com/video/4808/")


@pytest.fixture
def guarded_local_transport(monkeypatch):
    # 与 test_v027_media_streams 相同的显式 fixture 能力：仅本测试放行 127.0.0.1，生产默认不变。
    from cozone.core import media_transport
    original = media_transport._run_owned

    def run(request, **kwargs):
        kwargs["allow_loopback"] = True
        return original(request, **kwargs)

    monkeypatch.setattr(media_transport, "_run_owned", run)


def test_run_downloads_aes128_hls(tmp_path, monkeypatch, guarded_local_transport):
    with SiteServer() as server:
        add_hls(server, "cdn.test", "/hls/", encrypted=True, seconds=2.0)
        server.add_json("hg.test", "/api/videos/4808/episodes/1/playback",
                        {"data": {"title": "第1集", "streams": {"main": server.url("cdn.test", "/hls/index.m3u8")}}},
                        method="POST")
        monkeypatch.setattr(huangguo, "_API", server.url("hg.test", "/api/videos/{id}/episodes/{ep}/playback"))
        em = Emitter(io.StringIO())
        spec = TaskSpec(url="https://huangguoai.com/video/4808/", platform="sites", kind="single",
                        out_dir=str(tmp_path), options=TaskOptions(), ffmpeg=ffmpeg_exe())
        huangguo.run(spec, em)
        files = list(tmp_path.rglob("*.mp4"))
        assert files and files[0].stat().st_size > 1000
        assert em.fail == 0
