"""Real Twitch GQL/usher extractors on loopback; clips retain case-sensitive slugs and broadcaster folders."""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

import site_server as SS
from cozone.core import platforms
from cozone.core.errors import PermanentError, UnsupportedError
from cozone.engines import site_ytdl as SY
from cozone.engines.twitch_engine import TwitchEngine
from test_contracts_v018_engines import make_em, spec_of

GQL, USHER, MEDIA = "gql.twitch.tv", "usher.ttvnw.net", "media.example.test"
VIDEO = json.loads((Path(__file__).parent / "fixtures/twitch/video.json").read_text("utf-8"))
SLUG = "MixedCaseClip"
pytestmark = pytest.mark.skipif(not platforms.builtin("twitch"), reason="Twitch 已通过平台开关关闭")


@pytest.fixture
def site(monkeypatch):
    with SS.SiteServer() as server:
        SS.rewrite_transport(monkeypatch, server, [GQL, USHER, MEDIA])
        monkeypatch.setattr(SY, "_sleep", lambda n: None)
        playlist = SS.add_hls(server, MEDIA)
        server.add(USHER, "/vod/123.m3u8",
                   '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=120000,RESOLUTION=160x90,CODECS="avc1.42e01e,mp4a.40.2"\n'
                   + playlist + "\n")
        server.add(MEDIA, "/clip.mp4", SS.mp4_bytes())
        clip = {"id": "999", "title": "离线片段", "createdAt": "2026-01-02T20:00:00Z", "durationSeconds": 1,
                "broadcaster": {"id": "1", "displayName": "频道"},
                "curator": {"id": "2", "displayName": "剪辑者"},
                "playbackAccessToken": {"signature": "offline", "value": "{}"},
                "assets": [{"aspectRatio": 16 / 9,
                            "videoQualities": [{"sourceURL": server.url(MEDIA, "/clip.mp4"),
                                                "quality": "90", "frameRate": 10}]}]}
        def gql(hit):
            query = json.loads(hit.body)
            if isinstance(query, dict):
                body = {"data": {"videoPlaybackAccessToken": {"value": "{}", "signature": "offline"}}}
            else:
                op = query[0]["operationName"]
                if op == "ShareClipRenderStatus":
                    body = [{"data": {"clip": clip}}]
                elif op == "CollectionSideBar":
                    body = [{"data": {"collection": {"title": "合集", "items": {"edges": [{"node": VIDEO}]}}}}]
                elif op == "FilterableVideoTower_Videos":
                    node = {**VIDEO, "__typename": "Video"}
                    body = [{"data": {"user": {"id": "1", "videos": {"edges": [
                        {"__typename": "VideoEdge", "node": node}]}}}}]
                elif op == "ClipsCards__User":
                    node = {"id": "999", "__typename": "Clip", "url": f"https://clips.twitch.tv/{SLUG}",
                            "title": "离线片段", "createdAt": "2026-01-02T20:00:00Z"}
                    body = [{"data": {"user": {"id": "1", "clips": {"edges": [
                        {"__typename": "ClipEdge", "node": node}]}}}}]
                else:
                    assert op == "VideoMetadata", op
                    body = [{"data": {"video": copy.deepcopy(VIDEO)}}, {"data": {}}, {"data": {}}]
            return 200, {"Content-Type": "application/json"}, json.dumps(body)
        server.add(GQL, "/gql", gql, method="POST")
        yield server


def run(site, out, url, **opts):
    em, rec = make_em()
    spec = spec_of(url, out, "twitch", **opts)
    spec.ffmpeg = SS.ffmpeg_exe()
    with SS.local_only(site):
        TwitchEngine().run(spec, em)
    return em, rec


def test_recording_hls_and_clip_slug_use_broadcaster_folder(site, og_tmp):
    em, _ = run(site, og_tmp, "https://www.twitch.tv/videos/123")
    assert em.ok == 1 and (og_tmp / "twitch/频道/20260103_v123_离线录像.mp4").stat().st_size > 1000
    em, _ = run(site, og_tmp, f"https://clips.twitch.tv/{SLUG}")
    assert em.ok == 1 and (og_tmp / f"twitch/频道/20260103_{SLUG}_离线片段.mp4").stat().st_size > 1000


@pytest.mark.parametrize("url", ["https://www.twitch.tv/channel/videos", "https://www.twitch.tv/channel/clips",
                                 "https://www.twitch.tv/collections/AbCd"])
def test_real_flat_lists_and_collections(site, og_tmp, url):
    em, _ = run(site, og_tmp, url, stop_on_existing=1)
    assert em.ok == 1 and list((og_tmp / "twitch/频道").rglob("*.mp4"))


def test_clip_dry_run_writes_nothing_and_live_root_is_refused(site, og_tmp):
    em, rec = run(site, og_tmp / "dry", f"https://clips.twitch.tv/{SLUG}", dry_run=True)
    assert em.ok == 1 and rec.files("ok")[0]["dry_run"] and not (og_tmp / "dry").exists()
    before = site.count(GQL, "/gql")
    with pytest.raises(UnsupportedError):
        run(site, og_tmp / "live", "https://www.twitch.tv/channel")
    assert site.count(GQL, "/gql") == before


def test_subscriber_only_manifest_is_permanent(site, og_tmp):
    site.add_json(USHER, "/vod/123.m3u8", [{"error_code": "vod_manifest_restricted"}], status=403)
    with pytest.raises(PermanentError, match="只给订阅者"):
        run(site, og_tmp, "https://www.twitch.tv/videos/123")
