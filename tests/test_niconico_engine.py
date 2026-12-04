"""Real bundled NiconicoIE against handwritten guest/watch/access-rights and local AES-HLS fixtures."""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

import site_server as SS
from cozone.core import platforms
from cozone.core.errors import PermanentError, RateLimitedError
from cozone.engines import site_ytdl as SY
from cozone.engines.niconico_engine import NiconicoEngine
from test_contracts_v018_engines import make_em, spec_of

HOST, API, MEDIA = "www.nicovideo.jp", "nvapi.nicovideo.jp", "media.example.test"
WATCH = json.loads((Path(__file__).parent / "fixtures/niconico/watch.json").read_text("utf-8"))
pytestmark = pytest.mark.skipif(not platforms.builtin("niconico"), reason="niconico 已通过平台开关关闭")


@pytest.fixture
def site(monkeypatch):
    with SS.SiteServer() as server:
        SS.rewrite_transport(monkeypatch, server, [HOST, API])
        waits = []
        monkeypatch.setattr(SY, "_sleep", waits.append)
        server.waits = waits
        yield server


def video(server, ident="sm9", encrypted=False):
    playlist = SS.add_hls(server, MEDIA, base=f"/{ident}/", encrypted=encrypted)
    master = server.url(MEDIA, f"/{ident}/master.m3u8")
    server.add(MEDIA, f"/{ident}/master.m3u8",
               '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=120000,RESOLUTION=160x90,CODECS="avc1.42e01e,mp4a.40.2"\n'
               + playlist + "\n")
    watch = copy.deepcopy(WATCH)
    watch["data"]["video"]["id"] = ident
    server.add_json(HOST, f"/api/watch/v3_guest/{ident}", watch)
    server.add_json(API, f"/v1/watch/{ident}/access-rights/hls", {"data": {"contentUrl": master}}, method="POST")


def run(site, og_tmp, url, **opts):
    spec = spec_of(url, og_tmp / "dl", "niconico", **opts)
    spec.ffmpeg = SS.ffmpeg_exe()
    em, rec = make_em()
    with SS.local_only(site) as guard:
        NiconicoEngine().run(spec, em)
    return em, rec, guard


def test_real_guest_aes_hls_is_downloaded_by_ffmpeg_with_caption_and_account(site, og_tmp):
    video(site, encrypted=True)
    em, _, guard = run(site, og_tmp, f"https://{HOST}/watch/sm9")
    folder = og_tmp / "dl/niconico/投稿者"
    assert (folder / "20260103_sm9_测试视频.mp4").stat().st_size > 1000 and em.ok == 1
    assert (folder / ".og_account").is_file()
    assert "手写的离线夹具" in (folder / "20260103_sm9_测试视频.txt").read_text("utf-8")
    assert site.count(MEDIA, "/sm9/key.bin") >= 1 and any("127.0.0.1" in s for s in guard.handed)


def test_uploads_are_flat_paged_and_first_metadata_is_reused_then_incremental_stops(site, og_tmp):
    video(site, "sm9")
    video(site, "sm10")
    site.add_json(API, "/v2/users/42/videos", {"data": {"totalCount": 2,
                  "items": [{"essential": {"id": "sm9"}}]}}, query={"page": "1"})
    site.add_json(API, "/v2/users/42/videos", {"data": {"totalCount": 2,
                  "items": [{"essential": {"id": "sm10"}}]}}, query={"page": "2"})
    em, _, _ = run(site, og_tmp, f"https://{HOST}/user/42/video", stop_on_existing=1)
    assert em.ok == 2 and len(site.waits) == 1 and 10 <= site.waits[0] <= 20
    assert site.count(HOST, "/api/watch/v3_guest/sm9") == 1
    assert site.count(API, "/v2/users/42/videos") == 2
    em, rec, _ = run(site, og_tmp, f"https://{HOST}/user/42/video", stop_on_existing=1)
    assert em.ok == 0 and em.skip == 1 and any("连续 1" in s for s in rec.logs())
    assert site.count(API, "/v2/users/42/videos") == 3, "the second page must not be requested again"
    assert site.count(HOST, "/api/watch/v3_guest/sm9") == 1, "known uploader and file cost no detail request"


def test_dry_run_selects_real_guest_formats_without_writing_anything(site, og_tmp):
    video(site)
    em, rec, _ = run(site, og_tmp, f"https://{HOST}/watch/sm9", dry_run=True)
    assert em.ok == 1 and all(e.get("dry_run") for e in rec.files("ok"))
    assert not (og_tmp / "dl").exists()


@pytest.mark.parametrize("kind", ["mylist", "series"])
def test_public_lists_use_real_flat_endpoints_and_collection_folder(site, og_tmp, kind):
    video(site)
    owner = {"id": "42", "name": "投稿者"}
    entry = {"id": "sm9", "title": "测试视频"}
    if kind == "mylist":
        data = {"data": {"mylist": {"name": "公开列表", "owner": owner, "items": [{"video": entry}]}}}
        endpoint = "/v2/mylists/99"
    else:
        data = {"data": {"detail": {"title": "公开列表", "owner": owner}, "items": [entry]}}
        endpoint = "/v2/series/99"
    site.add_json(API, endpoint, data)
    em, rec, _ = run(site, og_tmp, f"https://{HOST}/{kind}/99", dry_run=True)
    assert em.ok == 1 and "公开列表" in rec.files("ok")[0]["path"]
    assert site.count(API, endpoint) == 2 and not (og_tmp / "dl").exists()


def test_missing_ffmpeg_refuses_before_any_request(og_tmp):
    em, _ = make_em()
    with SS.local_only(), pytest.raises(PermanentError, match="缺少 FFmpeg"):
        NiconicoEngine().run(spec_of(f"https://{HOST}/watch/sm9", og_tmp, "niconico"), em)


@pytest.mark.parametrize("text,fragment", [("This video is not available in your country", "只能在日本"),
                                          ("premium member", "付费"), ("Sensitive content", "显示设置"),
                                          ("video deleted", "已删除")])
def test_chinese_error_table(text, fragment):
    assert fragment in str(NiconicoEngine().error_for(text))
    assert isinstance(NiconicoEngine().error_for("HTTP Error 429"), RateLimitedError)
