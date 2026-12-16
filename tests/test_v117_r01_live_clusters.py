"""v1.1.7 R01 verification suite: Live lossless audio clusters, trial-clip blocker,
and QingGateway / QingLineProvider fast 1.8s timeout + 60s circuit breaker.

All unit tests run strictly offline (enforced via an explicit socket guard fixture),
plus a dedicated guarded live sanity test that verifies real overseas Bileizhen &
OiAPI FLAC resolution when network access is available.
"""
from __future__ import annotations

import io
import json
import os
import socket
import time
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

import pytest

from cozone.core import music_live_clusters as MLC
from cozone.core import qing_gateway as QG
from cozone.core import qing_music_provider as QP
from cozone.core.aggregation_models import CatalogItem
from cozone.core.media_transport import MediaTransportError, MetadataResponse
from cozone.core.music_live_clusters import (
    BileizhenNeteaseCluster,
    LIVE_CLUSTER_COOLDOWN_S,
    LIVE_CLUSTER_TIMEOUT_S,
    MIN_FULL_TRACK_BYTES,
    OiapiLosslessCluster,
    _is_title_artist_match,
    is_live_cluster_tripped,
    is_trial_or_invalid_stream_url,
    reset_live_cluster_breakers,
    resolve_via_live_lossless_clusters,
    trip_live_cluster,
    verify_full_audio_stream,
)
from cozone.core.qing_gateway import (
    CIRCUIT_BREAKER_COOLDOWN_S,
    DEFAULT_TIMEOUT,
    FAST_TIMEOUT_S,
    QingGateway,
    QingGatewayError,
    reset_gateway_circuit_breaker,
)
from cozone.core.qing_music_provider import (
    HAITANGW_COOLDOWN_S,
    HAITANGW_HOST,
    QING_FAST_TIMEOUT_S,
    QingLineProvider,
    is_qing_node_tripped,
    reset_qing_circuit_breakers,
)


class _FakeHTTPResp:
    """Minimal urllib-compatible response object for offline mock tests."""

    def __init__(
        self,
        body: bytes = b"",
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
        url: str = "",
    ) -> None:
        self._buf = io.BytesIO(body)
        self.status = status
        self.code = status
        self.headers = dict(headers or {})
        self.url = url
        self.closed = False

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def offline_env(monkeypatch: pytest.MonkeyPatch):
    """Forbid all real socket/DNS I/O and isolate all circuit breakers."""

    def _forbid(*args, **kwargs):
        raise AssertionError(f"Offline R01 unit test attempted real socket/DNS I/O: {args!r}")

    monkeypatch.setattr(socket, "create_connection", _forbid)
    monkeypatch.setattr(socket, "getaddrinfo", _forbid)
    reset_live_cluster_breakers()
    reset_qing_circuit_breakers()
    reset_gateway_circuit_breaker()
    yield
    reset_live_cluster_breakers()
    reset_qing_circuit_breakers()
    reset_gateway_circuit_breaker()


# ============================================================================
# 1. URL-Level Trial-Clip, /404, RS02 & SSRF Blocker
# ============================================================================


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        None,
        12345,
        "not-a-url",
        "file:///C:/Windows/win.ini",
        "javascript:alert(1)",
        "http://music.163.com/404",
        "https://cdn.example.test/404",
        "https://cdn.example.test/404.mp3",
        "https://cdn.example.test/music/404/file.flac",
        "http://ws.stream.qqmusic.qq.com/RS020039MnYb0qxYhV.mp3?vkey=abc",
        "https://ws.stream.qqmusic.qq.com/rs0200abcd.m4a",
        "https://dl.stream.qqmusic.qq.com/RS020012345.mp3",
        "https://cdn.example.test/audio/RS02_clip.mp3",
        "https://cdns-preview-d.dzcdn.net/stream/c-demo.mp3",
        "https://audio-ssl.itunes.apple.com/itunes-assets/AudioPreview125/demo.m4a",
        "https://p.scdn.co/mp3-preview/deadbeef",
        "https://cdn.example.test/trial/song.mp3",
        "https://cdn.example.test/audition/clip.mp3",
        "https://cdn.example.test/track.mp3?preview=1",
        "http://127.0.0.1:8080/track.flac",
        "https://localhost/track.flac",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/internal.flac",
        "http://192.168.1.1/lan.flac",
        "http://[::1]/loopback.flac",
        "https://nas.local/track.flac",
        "https://home.home.arpa/track.flac",
        "https://user:pass@cdn.example.test/track.flac",
    ],
)
def test_is_trial_or_invalid_stream_url_rejects_trials_404_rs02_and_ssrf(bad_url) -> None:
    assert is_trial_or_invalid_stream_url(bad_url) is True


@pytest.mark.parametrize(
    "good_url",
    [
        "http://m801.music.126.net/20261216/abc/jdymusic/track.flac?vuutv=xyz",
        "http://kw-er.kuwo.cn/abc/resource/trackmedia/F000000bYDlc2XxKLs.flac?format$flac",
        "https://dl.stream.qqmusic.qq.com/F0000039MnYb0qxYhV.flac?vkey=ok",
        "https://cdn.example.test/lossless/song.flac",
        "https://cdn.example.test/audio/high_320.mp3",
    ],
)
def test_is_trial_or_invalid_stream_url_accepts_public_full_stream_urls(good_url: str) -> None:
    assert is_trial_or_invalid_stream_url(good_url) is False


# ============================================================================
# 2. verify_full_audio_stream: Range 0-63, 481KB/960KB Rejection & Audio Magic
# ============================================================================


def test_verify_full_audio_stream_rejects_481kb_netease_preview_and_960kb_qq_trial(
    offline_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert MIN_FULL_TRACK_BYTES == 1_200_000
    seen_ranges: list[str] = []

    def _fake_open(req, *, timeout, proxy=None, opener=None):
        _ = (timeout, proxy, opener)
        seen_ranges.append(req.get_header("Range") or "")
        u = req.full_url
        if "netease_481kb" in u:
            return _FakeHTTPResp(
                b"ID3\x04\x00\x00\x00\x00\x00#TS" + b"\x00" * 52,
                status=206,
                headers={
                    "Content-Range": "bytes 0-63/481115",
                    "Content-Length": "64",
                    "Content-Type": "audio/mpeg",
                },
                url=u,
            )
        if "qq_960kb" in u:
            return _FakeHTTPResp(
                b"\xff\xfb\x90\x64" + b"\x00" * 60,
                status=206,
                headers={
                    "Content-Range": "bytes 0-63/960000",
                    "Content-Length": "64",
                    "Content-Type": "audio/mpeg",
                },
                url=u,
            )
        if "full_flac" in u:
            return _FakeHTTPResp(
                b"fLaC\x00\x00\x00\x22" + b"\x00" * 56,
                status=206,
                headers={
                    "Content-Range": "bytes 0-63/55397039",
                    "Content-Length": "64",
                    "Content-Type": "audio/mpeg; charset=UTF-8",
                },
                url=u,
            )
        raise AssertionError(f"Unexpected probe URL: {u}")

    monkeypatch.setattr(MLC, "_open_request", _fake_open)

    # 1. NetEase 481KB 30s VIP preview -> REJECTED!
    ok_ne, meta_ne = verify_full_audio_stream("http://m802.music.126.net/netease_481kb.mp3")
    assert ok_ne is False
    assert meta_ne["total_bytes"] == 481115
    assert meta_ne["codec"] == "mp3"
    assert meta_ne["status"] == 206

    # 2. QQ RS02 URL -> REJECTED immediately with 0 network calls!
    before_calls = len(seen_ranges)
    ok_rs02, meta_rs02 = verify_full_audio_stream("http://ws.stream.qqmusic.qq.com/RS020012345.mp3")
    assert ok_rs02 is False
    assert meta_rs02["status"] == 0
    assert len(seen_ranges) == before_calls

    # 3. 960KB short clip even on a non-RS02 URL -> REJECTED by min_bytes!
    ok_960, meta_960 = verify_full_audio_stream("http://dl.stream.qqmusic.qq.com/qq_960kb.mp3")
    assert ok_960 is False
    assert meta_960["total_bytes"] == 960000

    # 4. Real 55MB FLAC (even when CDN mislabels Content-Type as audio/mpeg!) -> ACCEPTED!
    ok_flac, meta_flac = verify_full_audio_stream("http://m801.music.126.net/full_flac.flac")
    assert ok_flac is True
    assert meta_flac == {
        "total_bytes": 55397039,
        "codec": "flac",
        "content_type": "audio/mpeg; charset=UTF-8",
        "status": 206,
    }
    assert all(r == "bytes=0-63" for r in seen_ranges)


@pytest.mark.parametrize(
    ("magic_bytes", "content_type", "expected_codec"),
    [
        (b"fLaC\x00\x00\x00\x22" + b"\x00" * 24, "audio/flac", "flac"),
        (b"ID3\x03\x00\x00\x00\x00\x00\x00" + b"\x00" * 24, "audio/mpeg", "mp3"),
        (b"\xff\xfb\x90\x00" + b"\x00" * 24, "audio/mpeg", "mp3"),
        (b"\xff\xf3\x80\x00" + b"\x00" * 24, "audio/mpeg", "mp3"),
        (b"\xff\xf2\x80\x00" + b"\x00" * 24, "audio/mpeg", "mp3"),
        (b"\x00\x00\x00\x18ftypM4A \x00\x00\x00\x00", "audio/mp4", "m4a"),
        (b"ftypisom\x00\x00\x02\x00", "audio/mp4", "m4a"),
        (b"OggS\x00\x02\x00\x00\x00\x00\x00\x00\x00\x00", "audio/ogg", "ogg"),
        (b"OggS\x00\x02\x00\x00" + b"OpusHead" + b"\x00" * 16, "audio/ogg", "opus"),
        (b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 16, "audio/wav", "wav"),
        (b"DSD \x1c\x00\x00\x00\x00\x00\x00\x00", "audio/x-dsf", "dsf"),
        (b"FRM8\x00\x00\x00\x00DSD ", "audio/x-dff", "dff"),
        (b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81", "audio/webm; codecs=opus", "opus"),
        (b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81", "audio/webm", "webm"),
    ],
)
def test_verify_full_audio_stream_recognizes_all_required_audio_magic_headers(
    offline_env,
    monkeypatch: pytest.MonkeyPatch,
    magic_bytes: bytes,
    content_type: str,
    expected_codec: str,
) -> None:
    monkeypatch.setattr(
        MLC,
        "_open_request",
        lambda req, **_kw: _FakeHTTPResp(
            magic_bytes,
            status=200,
            headers={"Content-Length": "15000000", "Content-Type": content_type},
            url=req.full_url,
        ),
    )
    ok, meta = verify_full_audio_stream("https://cdn.example.test/master_stream.bin")
    assert ok is True
    assert meta["codec"] == expected_codec
    assert meta["total_bytes"] == 15_000_000
    assert meta["status"] == 200


def test_verify_full_audio_stream_rejects_html_json_bad_status_and_ssrf_redirects(
    offline_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fake_open(req, **_kw):
        u = req.full_url
        if "html_error" in u:
            return _FakeHTTPResp(
                b"<!DOCTYPE html><html><body>Access Denied</body></html>",
                status=200,
                headers={"Content-Length": "5000000", "Content-Type": "text/html"},
            )
        if "webp_fake" in u:
            return _FakeHTTPResp(
                b"RIFF\x12\x34\x00\x00WEBPVP8 " + b"\x00" * 32,
                status=200,
                headers={"Content-Length": "5000000", "Content-Type": "image/webp"},
            )
        if "chunked_flac" in u:
            return _FakeHTTPResp(
                b"fLaC\x00\x00\x00\x22" + b"\x00" * 32,
                status=200,
                headers={"Content-Type": "audio/flac"},
            )
        if "redir_to_ssrf" in u:
            raise HTTPError(u, 302, "Found", {"Location": "http://127.0.0.1:8080/internal.flac"}, None)
        if "redir_to_rs02" in u:
            raise HTTPError(u, 302, "Found", {"Location": "http://ws.stream.qqmusic.qq.com/RS02001.mp3"}, None)
        if "redir_to_ok" in u:
            raise HTTPError(u, 302, "Found", {"Location": "https://cdn2.example.test/final.flac"}, None)
        if "final.flac" in u:
            return _FakeHTTPResp(
                b"fLaC\x00\x00\x00\x22" + b"\x00" * 32,
                status=206,
                headers={"Content-Range": "bytes 0-63/42000000", "Content-Type": "audio/flac"},
            )
        raise HTTPError(u, 404, "Not Found", {}, None)

    monkeypatch.setattr(MLC, "_open_request", _fake_open)

    ok_html, meta_html = verify_full_audio_stream("https://cdn.example.test/html_error.flac")
    assert ok_html is False and meta_html["codec"] == ""

    ok_webp, _ = verify_full_audio_stream("https://cdn.example.test/webp_fake.wav")
    assert ok_webp is False

    # Chunked stream (no fixed Content-Length/Content-Range) with valid fLaC magic passes
    ok_chunked, meta_chunked = verify_full_audio_stream("https://cdn.example.test/chunked_flac.flac")
    assert ok_chunked is True and meta_chunked["total_bytes"] == 0 and meta_chunked["codec"] == "flac"

    # Redirects to SSRF or RS02 trial are blocked before following!
    assert verify_full_audio_stream("https://cdn.example.test/redir_to_ssrf.flac")[0] is False
    assert verify_full_audio_stream("https://cdn.example.test/redir_to_rs02.flac")[0] is False

    # Redirect to valid public FLAC succeeds
    ok_redir, meta_redir = verify_full_audio_stream("https://cdn.example.test/redir_to_ok.flac")
    assert ok_redir is True and meta_redir["total_bytes"] == 42_000_000 and meta_redir["codec"] == "flac"

    # 404 fails cleanly
    ok_404, meta_404 = verify_full_audio_stream("https://cdn.example.test/missing.flac")
    assert ok_404 is False and meta_404["status"] == 404


# ============================================================================
# 3. Fuzzy Title + Artist Match Guard
# ============================================================================


@pytest.mark.parametrize(
    ("qt", "qa", "ct", "ca"),
    [
        ("晴天", "周杰伦", "晴天", "周杰伦"),
        ("晴天", "周杰伦", "晴天 (2003 Remaster)", "周杰伦"),
        ("渡口", "蔡琴", "渡口", [{"name": "蔡琴"}]),
        ("Hotel California", "Eagles", "Hotel California - 2013 Remaster", "The Eagles"),
        ("青花瓷", "周杰伦", "青花瓷", "周杰伦 (Jay Chou)"),
        ("珊瑚海", "周杰伦", "珊瑚海", "周杰伦 / 梁心颐"),
        ("Alive", "Sia", "Alive", "Sia"),
        ("晴天", "", "晴天", "周杰伦"),
    ],
)
def test_fuzzy_title_artist_match_accepts_genuine_matches(qt, qa, ct, ca) -> None:
    assert _is_title_artist_match(qt, qa, ct, ca) is True


@pytest.mark.parametrize(
    ("qt", "qa", "ct", "ca"),
    [
        ("晴天", "周杰伦", "七里香", "周杰伦"),
        ("晴天", "周杰伦", "晴天霹雳", "周杰伦"),
        ("渡口", "蔡琴", "渡口", "张学友"),
        ("晴天", "周杰伦", "晴天 (原唱 周杰伦)", "RyaVocal"),
        ("晴天", "周杰伦", "晴天 (DJ版)", "周杰伦"),
        ("晴天", "周杰伦", "晴天 (伴奏)", "周杰伦"),
        ("晴天", "周杰伦", "晴天 (Live)", "周杰伦"),
        ("Hotel California", "Eagles", "Hotel California (Cover)", "Eagles Tribute"),
        ("晴天", "周杰伦", "晴天", ""),
        ("", "周杰伦", "晴天", "周杰伦"),
    ],
)
def test_fuzzy_title_artist_match_rejects_wrong_songs_and_covers(qt, qa, ct, ca) -> None:
    assert _is_title_artist_match(qt, qa, ct, ca) is False


# ============================================================================
# 4. Mocked BileizhenNeteaseCluster & OiapiLosslessCluster + Racing + Breakers
# ============================================================================


def test_bileizhen_cluster_resolves_jymaster_and_looks_up_netease_id_for_non_wy_sources(
    offline_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_urls: list[str] = []

    def _fake_open(req, *, timeout, proxy=None, opener=None):
        _ = (proxy, opener)
        assert timeout <= LIVE_CLUSTER_TIMEOUT_S + 0.05
        u = req.full_url
        seen_urls.append(u)
        parsed = urlsplit(u)
        qs = parse_qs(parsed.query)

        if parsed.hostname == "music.163.com":
            # Simulate encrypted hex on cloudsearch/pc to verify search/get/web fallback!
            if "cloudsearch" in parsed.path:
                return _FakeHTTPResp(json.dumps({"result": "deadbeefhex"}).encode("utf-8"), status=200)
            body = {
                "code": 200,
                "result": {
                    "songs": [
                        {"id": 999999, "name": "渡口 (DJ版)", "artists": [{"name": "蔡琴"}]},
                        {
                            "id": 211277,
                            "name": "渡口",
                            "artists": [{"name": "蔡琴"}],
                            "album": {"picUrl": "http://p2.music.126.net/ferry_cover.jpg"},
                        },
                    ]
                },
            }
            return _FakeHTTPResp(json.dumps(body).encode("utf-8"), status=200)

        if parsed.hostname == "api.bileizhen.top":
            assert qs["id"] == ["211277"]
            lvl = qs["level"][0]
            if lvl == "jymaster":
                # 404 catalog miss must NOT trip breaker; should fall through to hires!
                raise HTTPError(u, 404, "Not Found", {}, io.BytesIO(b'{"success":false}'))
            if lvl == "hires":
                raise HTTPError(
                    u,
                    302,
                    "Found",
                    {"Location": "http://m801.music.126.net/211277_hires_24bit.flac"},
                    None,
                )

        if parsed.hostname == "m801.music.126.net":
            return _FakeHTTPResp(
                b"fLaC\x00\x00\x00\x22" + b"\x00" * 56,
                status=206,
                headers={"Content-Range": "bytes 0-63/98765432", "Content-Type": "audio/flac"},
            )
        raise AssertionError(f"Unexpected URL: {u}")

    monkeypatch.setattr(MLC, "_open_request", _fake_open)

    cluster = BileizhenNeteaseCluster()
    # Pass a numeric Kuwo RID with source="kw": MUST NOT treat Kuwo ID as NetEase ID!
    res = cluster.resolve("渡口", "蔡琴", source="kw", rid="293922", quality="hires")
    assert res is not None
    assert res["url"] == "http://m801.music.126.net/211277_hires_24bit.flac"
    assert res["codec"] == "flac"
    assert res["actual_quality"] == "hires"
    assert "Hi-Res" in res["badge_text"]
    assert res["source"] == "wy"
    assert res["cover_url"] == "https://p2.music.126.net/ferry_cover.jpg"
    assert res["total_bytes"] == 98_765_432
    assert isinstance(res["headers"], dict) and "User-Agent" in res["headers"]
    assert is_live_cluster_tripped("bileizhen") is False


def test_oiapi_kuwo_rejects_fuzzy_mismatch_and_falls_back_from_br1_preview_to_br2(
    offline_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def _fake_open(req, **_kw):
        u = req.full_url
        calls.append(u)
        parsed = urlsplit(u)
        qs = parse_qs(parsed.query)

        if parsed.hostname == "oiapi.net" and parsed.path == "/api/Kuwo":
            msg = qs["msg"][0]
            br = qs["br"][0]
            if "WrongSong" in msg:
                # Wrong song returned by OiAPI -> must be rejected by fuzzy guard!
                return _FakeHTTPResp(
                    json.dumps({
                        "code": 1,
                        "data": {
                            "song": "完全无关的歌",
                            "singer": "陌生歌手",
                            "picture": "https://img4.kuwo.cn/800.jpg",
                            "url": "http://kw-er.kuwo.cn/wrong.flac",
                        },
                    }).encode("utf-8"),
                    status=200,
                )
            if br == "1":
                # Simulate br=1 returning a broken/small preview clip -> fall back to br=2
                return _FakeHTTPResp(
                    json.dumps({
                        "code": 1,
                        "data": {
                            "song": "晴天",
                            "singer": "周杰伦",
                            "picture": "https://img4.kuwo.cn/star/albumcover/800/qingtian.jpg",
                            "url": "http://kw-er.kuwo.cn/small_481k.mp3",
                        },
                    }).encode("utf-8"),
                    status=200,
                )
            return _FakeHTTPResp(
                json.dumps({
                    "code": 1,
                    "data": {
                        "song": "晴天",
                        "singer": "周杰伦",
                        "picture": "https://img4.kuwo.cn/star/albumcover/800/qingtian.jpg",
                        "url": "http://kw-er.kuwo.cn/full_qingtian.flac",
                    },
                }).encode("utf-8"),
                status=200,
            )

        if parsed.hostname == "kw-er.kuwo.cn":
            if "small_481k" in u:
                return _FakeHTTPResp(
                    b"ID3\x03" + b"\x00" * 60,
                    status=206,
                    headers={"Content-Range": "bytes 0-63/481115", "Content-Type": "audio/mpeg"},
                )
            return _FakeHTTPResp(
                b"fLaC\x00\x00\x00\x22" + b"\x00" * 56,
                status=206,
                headers={"Content-Range": "bytes 0-63/55397039", "Content-Type": "audio/x-flac"},
            )
        raise AssertionError(f"Unexpected URL: {u}")

    monkeypatch.setattr(MLC, "_open_request", _fake_open)

    oiapi = OiapiLosslessCluster()

    # 1. Fuzzy mismatch rejected immediately (no br=2 retry, no Range probe on wrong.flac!)
    assert oiapi.resolve_kuwo("WrongSong", "周杰伦") is None
    assert len(calls) == 1
    assert not any("wrong.flac" in c for c in calls)

    # 2. br=1 returns 481KB preview -> rejected -> br=2 returns full 55MB FLAC + 800x800 cover!
    res = oiapi.resolve_kuwo("晴天", "周杰伦", quality="hires")
    assert res is not None
    assert res["url"] == "http://kw-er.kuwo.cn/full_qingtian.flac"
    assert res["codec"] == "flac"
    assert res["actual_quality"] == "lossless"
    assert res["source"] == "kw"
    assert res["cover_url"] == "https://img4.kuwo.cn/star/albumcover/800/qingtian.jpg"
    assert res["total_bytes"] == 55_397_039


def test_oiapi_music_163_rejects_481kb_vip_preview_and_accepts_full_track(
    offline_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fake_open(req, **_kw):
        u = req.full_url
        parsed = urlsplit(u)
        qs = parse_qs(parsed.query)
        if parsed.hostname == "oiapi.net" and parsed.path == "/api/Music_163":
            if qs.get("id") == ["211277"]:
                return _FakeHTTPResp(
                    json.dumps({
                        "code": 0,
                        "data": {
                            "items": [{
                                "name": "渡口",
                                "singers": [{"name": "蔡琴"}],
                                "picurl": "https://p2.music.126.net/cover.jpg",
                                "url": "http://m802.music.126.net/vip_30s_preview.mp3",
                            }]
                        },
                    }).encode("utf-8"),
                    status=200,
                )
            return _FakeHTTPResp(
                json.dumps({
                    "code": 0,
                    "data": {
                        "name": "自由飞翔",
                        "singers": [{"name": "凤凰传奇"}],
                        "picurl": "https://p2.music.126.net/full_cover.jpg",
                        "url": "http://m701.music.126.net/full_track_320k.mp3",
                    },
                }).encode("utf-8"),
                status=200,
            )
        if "vip_30s_preview" in u:
            return _FakeHTTPResp(
                b"ID3\x04" + b"\x00" * 60,
                status=206,
                headers={"Content-Range": "bytes 0-63/481115", "Content-Type": "audio/mpeg"},
            )
        if "full_track_320k" in u:
            return _FakeHTTPResp(
                b"ID3\x04" + b"\x00" * 60,
                status=206,
                headers={"Content-Range": "bytes 0-63/9420000", "Content-Type": "audio/mpeg"},
            )
        raise AssertionError(f"Unexpected URL: {u}")

    monkeypatch.setattr(MLC, "_open_request", _fake_open)
    oiapi = OiapiLosslessCluster()

    # 481KB VIP preview is strictly rejected
    assert oiapi.resolve_netease("渡口", "蔡琴", source="wy", rid="211277") is None

    # Full 9.4MB track passes verification
    res = oiapi.resolve_netease("自由飞翔", "凤凰传奇")
    assert res is not None
    assert res["url"] == "http://m701.music.126.net/full_track_320k.mp3"
    assert res["codec"] == "mp3"
    assert res["actual_quality"] == "exhigh"
    assert res["total_bytes"] == 9_420_000


def test_live_cluster_circuit_breakers_trip_on_timeout_and_5xx_and_recover_after_60s(
    offline_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    bz_hits = 0
    kw_hits = 0

    def _fake_open(req, **_kw):
        nonlocal bz_hits, kw_hits
        host = urlsplit(req.full_url).hostname
        if host == "api.bileizhen.top":
            bz_hits += 1
            raise TimeoutError("timed out")
        if host == "oiapi.net":
            kw_hits += 1
            raise HTTPError(req.full_url, 503, "Service Unavailable", {}, None)
        raise AssertionError(f"Unexpected host: {host}")

    monkeypatch.setattr(MLC, "_open_request", _fake_open)

    bz = BileizhenNeteaseCluster()
    oiapi = OiapiLosslessCluster()

    # First timeout trips bileizhen immediately (no cascade across 4 quality tiers!)
    assert bz.resolve("渡口", "蔡琴", source="wy", rid="211277") is None
    assert bz_hits == 1
    assert is_live_cluster_tripped("bileizhen") is True

    # Second call skips in < 5ms with 0 network calls
    t0 = time.perf_counter()
    assert bz.resolve("渡口", "蔡琴", source="wy", rid="211277") is None
    assert (time.perf_counter() - t0) < 0.01
    assert bz_hits == 1

    # 503 trips oiapi_kuwo immediately (no br=2 retry)
    assert oiapi.resolve_kuwo("晴天", "周杰伦") is None
    assert kw_hits == 1
    assert is_live_cluster_tripped("oiapi_kuwo") is True
    assert oiapi.resolve_kuwo("晴天", "周杰伦") is None
    assert kw_hits == 1

    # Advance monotonic clock past 60s -> breakers recover cleanly
    now_base = time.monotonic()
    monkeypatch.setattr(MLC.time, "monotonic", lambda: now_base + LIVE_CLUSTER_COOLDOWN_S + 1.0)
    assert is_live_cluster_tripped("bileizhen") is False
    assert is_live_cluster_tripped("oiapi_kuwo") is False


def test_resolve_via_live_lossless_clusters_races_and_prefers_jymaster_flac_over_lossy(
    offline_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fake_open(req, **_kw):
        u = req.full_url
        parsed = urlsplit(u)
        if parsed.hostname == "api.bileizhen.top":
            time.sleep(0.06)
            raise HTTPError(
                u,
                302,
                "Found",
                {"Location": "http://m801.music.126.net/master_192k.flac"},
                None,
            )
        if parsed.hostname == "oiapi.net" and parsed.path == "/api/Kuwo":
            time.sleep(0.02)
            return _FakeHTTPResp(
                json.dumps({
                    "code": 1,
                    "data": {
                        "song": "渡口",
                        "singer": "蔡琴",
                        "picture": "https://img4.kuwo.cn/800/ferry.jpg",
                        "url": "http://kw-er.kuwo.cn/ferry_cd.flac",
                    },
                }).encode("utf-8"),
                status=200,
            )
        if parsed.hostname == "oiapi.net" and parsed.path == "/api/Music_163":
            # Fastest responder, but lossy MP3 -> must NEVER preempt lossless FLAC!
            return _FakeHTTPResp(
                json.dumps({
                    "code": 0,
                    "data": {
                        "items": [{
                            "name": "渡口",
                            "singers": [{"name": "蔡琴"}],
                            "url": "http://m701.music.126.net/ferry_320k.mp3",
                        }]
                    },
                }).encode("utf-8"),
                status=200,
            )
        if "master_192k.flac" in u:
            return _FakeHTTPResp(
                b"fLaC\x00\x00\x00\x22" + b"\x00" * 56,
                status=206,
                headers={"Content-Range": "bytes 0-63/117339586", "Content-Type": "audio/flac"},
            )
        if "ferry_cd.flac" in u:
            return _FakeHTTPResp(
                b"fLaC\x00\x00\x00\x22" + b"\x00" * 56,
                status=206,
                headers={"Content-Range": "bytes 0-63/31000000", "Content-Type": "audio/x-flac"},
            )
        if "ferry_320k.mp3" in u:
            return _FakeHTTPResp(
                b"ID3\x04" + b"\x00" * 60,
                status=206,
                headers={"Content-Range": "bytes 0-63/9100000", "Content-Type": "audio/mpeg"},
            )
        raise AssertionError(f"Unexpected URL: {u}")

    monkeypatch.setattr(MLC, "_open_request", _fake_open)

    # 1. Racing with quality="hires": Bileizhen jymaster FLAC wins over faster lossy MP3 & Kuwo CD FLAC
    winner = resolve_via_live_lossless_clusters("渡口", "蔡琴", source="wy", rid="211277", quality="hires")
    assert winner is not None
    assert winner["url"] == "http://m801.music.126.net/master_192k.flac"
    assert winner["codec"] == "flac"
    assert winner["actual_quality"] == "jymaster"
    assert winner["total_bytes"] == 117_339_586

    # 2. When Bileizhen is circuit-broken, OiAPI Kuwo FLAC seamlessly wins!
    trip_live_cluster("bileizhen", cooldown_s=60.0)
    fallback_winner = resolve_via_live_lossless_clusters("渡口", "蔡琴", source="wy", rid="211277", quality="hires")
    assert fallback_winner is not None
    assert fallback_winner["url"] == "http://kw-er.kuwo.cn/ferry_cd.flac"
    assert fallback_winner["codec"] == "flac"
    assert fallback_winner["cover_url"] == "https://img4.kuwo.cn/800/ferry.jpg"

    # 3. Cooperative stop cancels immediately
    assert resolve_via_live_lossless_clusters("渡口", "蔡琴", stop=lambda: True) is None


# ============================================================================
# 5. QingGateway & QingLineProvider: 1.8s Fast Timeout + 60s Circuit Breaker
# ============================================================================


def test_qing_gateway_fast_1_8s_default_timeout_and_60s_circuit_breaker(
    offline_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert FAST_TIMEOUT_S == 1.8
    assert DEFAULT_TIMEOUT == 1.8
    assert CIRCUIT_BREAKER_COOLDOWN_S == 60.0

    observed_timeouts: list[float] = []

    class _TimeoutOpener:
        def open(self, req, timeout=None):
            _ = req
            observed_timeouts.append(float(timeout))
            raise TimeoutError("timed out")

    gw = QingGateway(opener=_TimeoutOpener())
    with pytest.raises(QingGatewayError, match="超时"):
        gw.resolve("wy", "211277", "lossless")

    # Default timeout passed to opener is bounded to <= 1.8s (never 12s!)
    assert observed_timeouts and all(t <= 1.81 for t in observed_timeouts)
    assert gw.is_circuit_open() is True

    # Subsequent call during 60s cooldown fails immediately (< 5ms) with ZERO new opener calls!
    before = len(observed_timeouts)
    t0 = time.perf_counter()
    with pytest.raises(QingGatewayError, match="熔断冷却中"):
        gw.resolve("wy", "211277", "lossless")
    assert (time.perf_counter() - t0) < 0.01
    assert len(observed_timeouts) == before

    # Advance monotonic clock past 60s -> breaker closes and retries cleanly
    base_now = time.monotonic()
    monkeypatch.setattr(QG.time, "monotonic", lambda: base_now + CIRCUIT_BREAKER_COOLDOWN_S + 1.0)
    assert gw.is_circuit_open() is False


def test_qing_gateway_5xx_trips_60s_breaker_and_skips_second_call(offline_env) -> None:
    resolve_calls = 0

    class _502Opener:
        def open(self, req, timeout=None):
            nonlocal resolve_calls
            _ = timeout
            if req.selector.endswith("/gateway/ticket"):
                return _FakeHTTPResp(
                    json.dumps({"ticket": "tk-1", "expiresAt": int((time.time() + 3600) * 1000)}).encode("utf-8"),
                    status=200,
                )
            resolve_calls += 1
            raise HTTPError(req.full_url, 502, "Bad Gateway", {}, None)

    gw = QingGateway(opener=_502Opener())
    with pytest.raises(QingGatewayError, match="502"):
        gw.resolve("wy", "211277", "hires")
    assert resolve_calls == len(QG.BASES)
    assert gw.is_circuit_open() is True

    with pytest.raises(QingGatewayError, match="熔断冷却中"):
        gw.resolve("wy", "211277", "lossless")
    assert resolve_calls == len(QG.BASES)


def test_qing_music_provider_haitangw_1_8s_timeout_and_immediate_60s_breaker(
    offline_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert QING_FAST_TIMEOUT_S == 1.8
    assert HAITANGW_COOLDOWN_S == 60.0

    haitangw_timeouts: list[float] = []
    gw_calls = 0

    def _fetch(url: str, **kwargs):
        parsed = urlsplit(url)
        if parsed.hostname == HAITANGW_HOST:
            haitangw_timeouts.append(float(kwargs.get("timeout", 99.0)))
            raise MediaTransportError("媒体请求超过总时限 timeout")
        if parsed.hostname == "music-api.gdstudio.xyz":
            qs = parse_qs(parsed.query)
            if qs["br"][0] == "999":
                return MetadataResponse(
                    url,
                    json.dumps({"url": "https://m801.music.126.net/fallback.flac", "br": 1411, "size": 42000000}).encode(),
                    "application/json",
                )
            return MetadataResponse(url, b"{}", "application/json")
        raise AssertionError(f"Unexpected URL: {url}")

    class _TrapGateway:
        def resolve(self, *_a, **_kw):
            nonlocal gw_calls
            gw_calls += 1
            raise AssertionError("Gateway should be skipped immediately after haitangw timeout!")

    provider = QingLineProvider(
        source_id="wy",
        provider_id="qing_wy",
        name="小云源",
        fetch=_fetch,
        gateway=_TrapGateway(),
    )
    item = CatalogItem("qing_wy", "211277", "music", "渡口", creators=("蔡琴",), duration=227)

    opts = provider.detail(item, timeout=25)
    assert len(haitangw_timeouts) == 1
    assert haitangw_timeouts[0] <= 1.81
    assert gw_calls == 0
    assert is_qing_node_tripped(HAITANGW_HOST) is True
    assert len(opts) == 1 and opts[0].format == "FLAC"

    # Cooldown lasts 60s and expires cleanly after 60s
    base_now = time.monotonic()
    monkeypatch.setattr(QP.time, "monotonic", lambda: base_now + 30.0)
    assert is_qing_node_tripped(HAITANGW_HOST) is True
    monkeypatch.setattr(QP.time, "monotonic", lambda: base_now + HAITANGW_COOLDOWN_S + 1.0)
    assert is_qing_node_tripped(HAITANGW_HOST) is False


# ============================================================================
# 6. Guarded Live Sanity Check (enabled via pytest --network; skipped offline)
# ============================================================================


@pytest.mark.network
def test_live_sanity_bileizhen_and_oiapi_clusters() -> None:
    """Guarded live sanity check verifying real full-length FLAC resolution on overseas IP."""
    if os.environ.get("COZONE_SKIP_LIVE_TESTS") == "1":
        pytest.skip("COZONE_SKIP_LIVE_TESTS=1; skipping live cluster sanity check")

    reset_live_cluster_breakers()
    try:
        # 1. BileizhenNeteaseCluster: 蔡琴 - 渡口 (wy id 211277) -> real 24bit/192kHz jymaster/hires FLAC
        bz_res = BileizhenNeteaseCluster().resolve("渡口", "蔡琴", source="wy", rid="211277", quality="hires")
        # 2. OiapiLosslessCluster (Kuwo): 周杰伦 - 晴天 (signed FLAC + 800x800 cover)
        kw_res = OiapiLosslessCluster().resolve_kuwo("晴天", "周杰伦", quality="hires")
        # 3. End-to-end concurrent live cluster racer
        raced_res = resolve_via_live_lossless_clusters("晴天", "周杰伦", quality="hires")

        if bz_res is None and kw_res is None and raced_res is None:
            pytest.skip("Live upstream clusters temporarily unavailable from this network")

        if bz_res is not None:
            assert bz_res["codec"] == "flac"
            assert bz_res["total_bytes"] >= MIN_FULL_TRACK_BYTES
            assert is_trial_or_invalid_stream_url(bz_res["url"]) is False

        if kw_res is not None:
            assert kw_res["codec"] in ("flac", "ogg", "mp3")
            assert kw_res["total_bytes"] >= MIN_FULL_TRACK_BYTES
            assert is_trial_or_invalid_stream_url(kw_res["url"]) is False
            assert kw_res["cover_url"].startswith("https://")

        if raced_res is not None:
            assert raced_res["total_bytes"] >= MIN_FULL_TRACK_BYTES
            assert is_trial_or_invalid_stream_url(raced_res["url"]) is False
    finally:
        reset_live_cluster_breakers()
