"""COZONE v1.1.7 R03 verification suite — FreeMusicHub & LosslessRouter Playability Overhaul.

Covers:
1. Instant fake-seed & synthetic-ID bypass (0ms wasted on primary provider for seed_*,
   bench_*, demo_*, radio_*, rec_*, empty rid, and ia_hires/seed/recommender/radio/for_you).
2. ia_hires real Internet Archive identifier fast lookup (3.5s timeout) vs seed_* skip.
3. Strict trial-clip & /404 blocker across ALL phases (RS02 18s, 481KB NetEase 30s VIP,
   960KB QQ 18s clip, 0-byte bodies, HTML 404, short-track <65s exemption, zero caching).
4. Fast per-host 60s circuit breakers on dead/geo-blocked gateways:
   music-api.gdstudio.xyz (521/5xx), api.i-meto.com (401/403), mobi.kuwo.cn (407),
   music.haitangw.cc (timeout) — ensuring subsequent tracks resolve well under < 1.5s.
5. Live lossless cluster priority (music_live_clusters lazy contract) & universal fallback
   cascade (music_ytdlp_fallback lazy contract including Bilibili 127.0.0.1 loopback proxy
   + custom headers preservation).
6. Zero automatic netdisk probing in normal playback (allow_netdisk_probe=False default)
   while allowing explicit opt-in (allow_netdisk_probe=True).
7. ResolvedStream.headers backward compatibility & CnHifiResolvedStream subclass safety.
"""
from __future__ import annotations

import io
from pathlib import Path
import socket
import sys
import threading
import time
from types import ModuleType, SimpleNamespace
from urllib.error import HTTPError, URLError
import urllib.request

import pytest

from cozone.core import free_music_hub as hub_mod
from cozone.core import music_lossless_router as router_mod
from cozone.core.aggregation_models import CatalogItem
from cozone.core.cnhifi_direct_bridge import CnHifiDirectMasterBridge, CnHifiResolvedStream
from cozone.core.free_music_hub import (
    FreeMusicHub,
    FreeMusicTrack,
    GATEWAY_FAILURE_COOLDOWN_S,
    GDSTUDIO_HOST,
    IMETO_HOST,
    KUWO_SEARCH_HOST,
    MIN_FULL_TRACK_BYTES,
    ResolvedStream,
    is_music_node_tripped,
    is_synthetic_track_id,
    is_trial_or_invalid_stream_url,
    reset_music_node_breakers,
    trip_music_node,
)
from cozone.core.music_lossless_router import (
    ClusterCandidate,
    HedgedLosslessResolver,
    clear_extra_lossless_resolvers,
    is_netdisk_probe_resolver,
    is_rejected_trial_stream,
    is_stream_lossless,
)
from cozone.core.music_playback import PlaybackError
from cozone.core.qing_gateway import QingGateway, QingGatewayError
from cozone.core.qing_music_provider import HAITANGW_HOST, reset_qing_circuit_breakers


@pytest.fixture(autouse=True)
def _offline_isolated_env(monkeypatch: pytest.MonkeyPatch):
    """Forbid all real network/DNS I/O and reset breakers & extra resolvers per test."""

    def _forbid(*args, **kwargs):
        raise AssertionError(f"R03 offline test attempted real socket/DNS call: {args!r}")

    monkeypatch.setattr(socket, "create_connection", _forbid)
    monkeypatch.setattr(socket, "getaddrinfo", _forbid)
    reset_music_node_breakers()
    reset_qing_circuit_breakers()
    clear_extra_lossless_resolvers()
    yield
    reset_music_node_breakers()
    reset_qing_circuit_breakers()
    clear_extra_lossless_resolvers()


class _EmptyRegistry:
    def providers(self):
        return []


class _StaticRegistry:
    def __init__(self, items_by_provider: dict[str, list[CatalogItem]], *, errors: dict[str, Exception] | None = None):
        self.search_calls: list[tuple[str, str]] = []
        errs = dict(errors or {})
        self._provs = []
        for pid, items in items_by_provider.items():
            def _make_search(_pid: str = pid, _items: list[CatalogItem] = items):
                def _search(q: str, *_a, **_kw):
                    self.search_calls.append((_pid, q))
                    if _pid in errs:
                        raise errs[_pid]
                    return SimpleNamespace(items=list(_items))
                return _search

            self._provs.append(SimpleNamespace(info=SimpleNamespace(id=pid), search=_make_search()))

    def providers(self):
        return list(self._provs)


class _DeadQingGateway(QingGateway):
    def __init__(self, exc_factory=None):
        super().__init__(opener=SimpleNamespace(open=lambda *_a, **_kw: None))
        self.calls: list[tuple[str, str, str]] = []
        self._exc_factory = exc_factory or (lambda: QingGatewayError("网关请求超时"))

    def resolve(self, source: str, rid: str, level: str, *, cancel=None, timeout=12.0, fresh=False):
        _ = (cancel, timeout, fresh)
        self.calls.append((source, rid, level))
        raise self._exc_factory()


class _FakeHTTPResponse:
    def __init__(self, body: bytes, status: int = 206, headers: dict[str, str] | None = None):
        self._buf = io.BytesIO(body)
        self.status = status
        self.headers = dict(headers or {})

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def _inject_fake_module(monkeypatch: pytest.MonkeyPatch, name: str, **attrs) -> ModuleType:
    mod = ModuleType(name)
    for k, v in attrs.items():
        setattr(mod, k, v)
    monkeypatch.setitem(sys.modules, name, mod)
    return mod


# ============================================================================
# 1. Instant Fake-Seed & Synthetic-ID Bypass (0ms Wasted) + ia_hires Handling
# ============================================================================


@pytest.mark.parametrize(
    ("source", "rid", "expected"),
    [
        ("qq", "", True),
        ("wy", "   ", True),
        ("qq", "seed_mandopop_01", True),
        ("wy", "SEED_CLASSICAL_02", True),
        ("qq", "bench_ref_01", True),
        ("wy", "demo_album_9", True),
        ("qq", "radio_jazz_004", True),
        ("wy", "rec_for_you_07", True),
        ("ia_hires", "seed_classical_02", True),
        ("ia_hires", "gd1977-05-08.sbd.flac16", True),
        ("seed", "123456", True),
        ("recommender", "123456", True),
        ("radio", "123456", True),
        ("for_you", "123456", True),
        ("qq", "0039MnYb0qxYhV", False),
        ("wy", "186016", False),
        ("kw", "123456", False),
        ("kg", "a" * 32, False),
        ("mg", "60054701923", False),
    ],
)
def test_synthetic_track_id_detection(source: str, rid: str, expected: bool) -> None:
    assert is_synthetic_track_id(source, rid) is expected


def test_fake_seed_bypass_never_queries_primary_provider_and_uses_live_clusters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw = _DeadQingGateway(lambda: AssertionError("Primary gateway must NEVER receive synthetic seed_* rid!"))
    gd_calls: list[str] = []
    live_calls: list[dict[str, object]] = []

    def _fake_live_clusters(title, artist="", *, source="", rid="", quality="hires", proxy=None, stop=None):
        live_calls.append({"title": title, "artist": artist, "source": source, "rid": rid, "quality": quality})
        return {
            "url": "https://m801.music.126.net/live_cluster_qingtian.flac",
            "codec": "flac",
            "actual_quality": "hires",
            "badge_text": "Hi-Res · FLAC",
            "source": "wy",
            "source_label": "网易云无损",
            "headers": {"Referer": "https://music.163.com/"},
            "total_bytes": 38_500_000,
        }

    _inject_fake_module(
        monkeypatch,
        "cozone.core.music_live_clusters",
        MIN_FULL_TRACK_BYTES=1_200_000,
        is_trial_or_invalid_stream_url=lambda _u: False,
        verify_full_audio_stream=lambda u, **_kw: (True, {"total_bytes": 38_500_000, "codec": "flac", "status": 206}),
        resolve_via_live_lossless_clusters=_fake_live_clusters,
    )

    hub = FreeMusicHub(
        registry=_EmptyRegistry(),
        gateway=gw,
        cache_path=tmp_path / "covers.json",
        hydrate_covers=False,
    )
    hub._http_json_get = lambda url, **_kw: gd_calls.append(url) or {}  # type: ignore[method-assign]

    seed_track = FreeMusicTrack(
        track_id="seed:mandopop:01",
        source="qq",
        rid="seed_mandopop_01",
        title="晴天",
        artist="周杰伦",
        duration_s=269,
    )
    t0 = time.perf_counter()
    stream = hub.resolve_stream(seed_track, quality="hires")
    elapsed = time.perf_counter() - t0

    assert gw.calls == [], "Fake seed_* rid must never hit QingGateway!"
    assert gd_calls == [], "Fake seed_* rid must never hit GDStudio!"
    assert len(live_calls) == 1
    assert live_calls[0]["title"] == "晴天"
    assert live_calls[0]["artist"] == "周杰伦"
    assert live_calls[0]["rid"] == ""  # Fake seed_* stripped before live cluster lookup
    assert stream.url == "https://m801.music.126.net/live_cluster_qingtian.flac"
    assert stream.actual_quality == "hires"
    assert stream.codec == "flac"
    assert stream.headers == {"Referer": "https://music.163.com/"}
    assert elapsed < 0.5


def test_fake_seed_parallel_quick_search_wy_kw_wins_when_live_clusters_miss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw_seen: list[tuple[str, str, str]] = []

    class _RealIdOnlyGateway(QingGateway):
        def __init__(self):
            super().__init__(opener=SimpleNamespace(open=lambda *_a, **_kw: None))

        def resolve(self, source: str, rid: str, level: str, *, cancel=None, timeout=12.0, fresh=False):
            _ = (cancel, timeout, fresh)
            assert not rid.startswith("seed_"), f"Synthetic rid leaked to gateway: {rid}"
            gw_seen.append((source, rid, level))
            if source == "wy" and rid == "186016":
                return {"url": "https://m801.music.126.net/real_wy_186016.flac", "size_bytes": 32_000_000}
            return {}

    _inject_fake_module(
        monkeypatch,
        "cozone.core.music_live_clusters",
        MIN_FULL_TRACK_BYTES=1_200_000,
        is_trial_or_invalid_stream_url=lambda _u: False,
        resolve_via_live_lossless_clusters=lambda *_a, **_kw: None,
    )

    reg = _StaticRegistry(
        {
            "qing_wy": [CatalogItem("qing_wy", "186016", "music", "晴天", creators=("周杰伦",), duration=269)],
            "qing_kw": [CatalogItem("qing_kw", "778899", "music", "晴天", creators=("周杰伦",), duration=269)],
        }
    )
    hub = FreeMusicHub(
        registry=reg,
        gateway=_RealIdOnlyGateway(),
        cache_path=tmp_path / "covers.json",
        hydrate_covers=False,
        verify_streams=False,
    )
    seed_tr = FreeMusicTrack("rec:01", "recommender", "rec_daily_01", "晴天", "周杰伦", duration_s=269)
    stream = hub.resolve_stream(seed_tr, quality="lossless")

    assert stream.url == "https://m801.music.126.net/real_wy_186016.flac"
    assert stream.codec == "flac"
    assert ("wy", "186016", "lossless") in gw_seen


def test_ia_hires_fake_seed_skips_archive_while_real_ia_identifier_uses_3_5s_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ia_requests: list[tuple[str, float]] = []
    uni_calls: list[tuple[str, str, int]] = []

    def _fake_http_json(url: str, *, referer: str = "", timeout: float = 3.5):
        _ = referer
        ia_requests.append((url, timeout))
        if "/metadata/gd1977-05-08.sbd.flac16" in url:
            return {
                "files": [
                    {"name": "d1t05_scarlet_begonias.flac", "title": "Scarlet Begonias", "format": "24bit Flac", "size": "54000000"},
                    {"name": "d1t05_scarlet_begonias.mp3", "title": "Scarlet Begonias", "format": "VBR MP3", "size": "9000000"},
                ]
            }
        return {}

    def _fake_universal(title: str, artist: str = "", *, duration_hint_s: int = 0, proxy=None, stop=None):
        _ = (proxy, stop)
        uni_calls.append((title, artist, duration_hint_s))
        return {
            "url": "https://rr3---sn-demo.googlevideo.com/videoplayback?mime=audio/webm",
            "codec": "opus",
            "actual_quality": "exhigh",
            "badge_text": "YouTube · Opus",
            "source": "youtube",
            "source_label": "YouTube 音频",
            "duration_s": 592,
            "headers": {},
        }

    _inject_fake_module(
        monkeypatch,
        "cozone.core.music_live_clusters",
        MIN_FULL_TRACK_BYTES=1_200_000,
        is_trial_or_invalid_stream_url=lambda _u: False,
        resolve_via_live_lossless_clusters=lambda *_a, **_kw: None,
    )
    _inject_fake_module(
        monkeypatch,
        "cozone.core.music_ytdlp_fallback",
        resolve_via_universal_fallback=_fake_universal,
    )

    hub = FreeMusicHub(
        registry=_EmptyRegistry(),
        gateway=_DeadQingGateway(),
        cache_path=tmp_path / "covers.json",
        hydrate_covers=False,
        verify_streams=False,
    )
    hub._http_json_get = _fake_http_json  # type: ignore[method-assign]

    # Case 1: ia_hires with fake seed_classical_02 -> ZERO Internet Archive calls, straight to live/universal fallback
    fake_ia = FreeMusicTrack(
        "seed:classical:02",
        "ia_hires",
        "seed_classical_02",
        "Symphony No. 5 in C-Sharp Minor: IV. Adagietto",
        "Berliner Philharmoniker",
        duration_s=592,
    )
    s_fake = hub.resolve_stream(fake_ia, quality="hires")
    assert ia_requests == [], "ia_hires with seed_* must skip archive.org completely!"
    assert len(uni_calls) == 1
    assert uni_calls[0][2] == 592
    assert s_fake.source == "youtube"
    assert s_fake.codec == "opus"

    # Case 2: ia_hires with real Internet Archive identifier -> queries archive.org/metadata with 3.5s timeout
    real_ia = FreeMusicTrack(
        "ia_hires:gd77",
        "ia_hires",
        "gd1977-05-08.sbd.flac16",
        "Scarlet Begonias",
        "Grateful Dead",
        duration_s=548,
    )
    s_real = hub.resolve_stream(real_ia, quality="hires")
    assert len(ia_requests) == 1
    assert "/metadata/gd1977-05-08.sbd.flac16" in ia_requests[0][0]
    assert ia_requests[0][1] == pytest.approx(3.5)
    assert s_real.url == "https://archive.org/download/gd1977-05-08.sbd.flac16/d1t05_scarlet_begonias.flac"
    assert s_real.codec == "flac"
    assert s_real.actual_quality == "hires"


# ============================================================================
# 2. Strict Trial-Clip & /404 & 0-Byte Blocker Across ALL Phases
# ============================================================================


def test_trial_url_and_range_probe_rejects_rs02_481kb_960kb_404_and_0byte(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert MIN_FULL_TRACK_BYTES == 1_200_000
    assert is_trial_or_invalid_stream_url("") is True
    assert is_trial_or_invalid_stream_url("http://music.163.com/404") is True
    assert is_trial_or_invalid_stream_url("http://ws.stream.qqmusic.qq.com/RS020039MnYb0qxYhV.mp3?vkey=abc") is True
    assert is_trial_or_invalid_stream_url("https://dl.stream.qqmusic.qq.com/RS02112233.m4a") is True
    assert is_trial_or_invalid_stream_url("https://m801.music.126.net/full_track.flac") is False

    # Force fallback stdlib Range: bytes=0-63 prober (independent of music_live_clusters)
    monkeypatch.setattr(hub_mod, "_load_live_clusters_module", lambda: None)

    responses = {
        "https://m801.music.126.net/vip_30s_481kb.mp3": (
            b"ID3\x03\x00" + b"\x00" * 59,
            206,
            {"Content-Type": "audio/mpeg", "Content-Range": "bytes 0-63/492544"},
        ),
        "https://dl.stream.qqmusic.qq.com/M500_18s_960kb.mp3": (
            b"\xff\xfb\x90\x64" + b"\x00" * 60,
            206,
            {"Content-Type": "audio/mpeg", "Content-Range": "bytes 0-63/983040"},
        ),
        "https://m801.music.126.net/zero_body.flac": (
            b"",
            200,
            {"Content-Type": "audio/flac", "Content-Length": "0"},
        ),
        "https://m801.music.126.net/html_fake.mp3": (
            b"<html><body>404 Not Found</body></html>",
            200,
            {"Content-Type": "text/html", "Content-Length": "5000000"},
        ),
        "https://m801.music.126.net/short_550kb.mp3": (
            b"ID3\x03\x00" + b"\x00" * 59,
            206,
            {"Content-Type": "audio/mpeg", "Content-Range": "bytes 0-63/563200"},
        ),
        "https://m801.music.126.net/full_track_32mb.flac": (
            b"fLaC\x00\x00\x00\x22" + b"\x00" * 56,
            206,
            {"Content-Type": "audio/flac", "Content-Range": "bytes 0-63/32450120"},
        ),
        "https://m801.music.126.net/full_opus.webm": (
            b"\x1a\x45\xdf\xa3" + b"\x00" * 60,
            206,
            {"Content-Type": "audio/webm", "Content-Range": "bytes 0-63/4500000"},
        ),
        "https://m801.music.126.net/full_aac.m4a": (
            b"\x00\x00\x00\x18ftypM4A " + b"\x00" * 52,
            206,
            {"Content-Type": "audio/mp4", "Content-Range": "bytes 0-63/5200000"},
        ),
    }

    class _ProbeOpener:
        def open(self, req, timeout=None):
            _ = timeout
            assert req.headers.get("Range") == "bytes=0-63"
            body, status, hdrs = responses[req.full_url]
            return _FakeHTTPResponse(body, status=status, headers=hdrs)

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_h: _ProbeOpener())
    hub = FreeMusicHub(
        registry=_EmptyRegistry(),
        cache_path=tmp_path / "covers.json",
        hydrate_covers=False,
        verify_streams=True,
    )

    # 481KB 30s NetEase VIP preview -> REJECTED
    ok_481, meta_481 = hub._probe_audio_url("https://m801.music.126.net/vip_30s_481kb.mp3")
    assert ok_481 is False and meta_481["total_bytes"] == 492544

    # 960KB 18s QQ clip -> REJECTED
    ok_960, meta_960 = hub._probe_audio_url("https://dl.stream.qqmusic.qq.com/M500_18s_960kb.mp3")
    assert ok_960 is False and meta_960["total_bytes"] == 983040

    # 0-byte body -> REJECTED
    ok_zero, _ = hub._probe_audio_url("https://m801.music.126.net/zero_body.flac")
    assert ok_zero is False

    # HTML masquerading as MP3 -> REJECTED
    ok_html, _ = hub._probe_audio_url("https://m801.music.126.net/html_fake.mp3")
    assert ok_html is False

    # RS02 URL -> REJECTED immediately with 0 probe requests
    ok_rs02, _ = hub._probe_audio_url("http://ws.stream.qqmusic.qq.com/RS020039MnYb0qxYhV.mp3")
    assert ok_rs02 is False

    # Full 32MB FLAC + WebM Opus + M4A AAC -> ACCEPTED
    ok_full, meta_full = hub._probe_audio_url("https://m801.music.126.net/full_track_32mb.flac")
    assert ok_full is True
    assert meta_full["total_bytes"] == 32450120
    assert meta_full["codec"] == "flac"

    ok_opus, meta_opus = hub._probe_audio_url("https://m801.music.126.net/full_opus.webm")
    assert ok_opus is True and meta_opus["codec"] == "opus"

    ok_aac, meta_aac = hub._probe_audio_url("https://m801.music.126.net/full_aac.m4a")
    assert ok_aac is True and meta_aac["codec"] == "m4a"

    # Short-track (< 65s) exemption vs normal-length strict 1.2MB floor
    short_stream = ResolvedStream("https://m801.music.126.net/short_550kb.mp3", "exhigh", "320k", "mp3", "wy", "网易云")
    normal_track = FreeMusicTrack("wy:1", "wy", "1", "Normal Song", "Artist", duration_s=240)
    unknown_dur_track = FreeMusicTrack("wy:2", "wy", "2", "Unknown Dur", "Artist", duration_s=0)
    short_track = FreeMusicTrack("wy:3", "wy", "3", "Short Interlude", "Artist", duration_s=45)

    assert hub._verify_stream(short_stream, track=normal_track) is None
    assert hub._verify_stream(short_stream, track=unknown_dur_track) is None
    assert hub._verify_stream(short_stream, track=short_track) is short_stream

    # Even for short tracks (<65s), RS02 and 0-byte are STILL strictly rejected!
    rs02_stream = ResolvedStream("http://ws.stream.qqmusic.qq.com/RS02short.mp3", "standard", "128k", "mp3", "qq", "QQ音乐")
    zero_stream = ResolvedStream("https://m801.music.126.net/zero_body.flac", "lossless", "FLAC", "flac", "wy", "网易云")
    assert hub._verify_stream(rs02_stream, track=short_track) is None
    assert hub._verify_stream(zero_stream, track=short_track) is None


def test_resolve_stream_blocks_rs02_and_481kb_across_all_phases_and_rescues_via_universal_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Qing RS02 + GDStudio 481KB VIP preview + Meting /404 -> all blocked, universal fallback rescues."""

    class _Rs02QingGateway(QingGateway):
        def __init__(self):
            super().__init__(opener=SimpleNamespace(open=lambda *_a, **_kw: None))

        def resolve(self, *_a, **_kw):
            return {"url": "http://ws.stream.qqmusic.qq.com/RS020039MnYb0qxYhV.mp3"}

    class _TrialMetingOpener:
        def open(self, req, timeout=None):
            _ = timeout
            if "meting" in req.full_url:
                raise HTTPError(req.full_url, 302, "Found", {"Location": "http://music.163.com/404"}, None)
            raise AssertionError(f"Unexpected URL: {req.full_url}")

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_h: _TrialMetingOpener())

    _inject_fake_module(
        monkeypatch,
        "cozone.core.music_ytdlp_fallback",
        resolve_via_universal_fallback=lambda title, artist="", **_kw: {
            "url": "http://127.0.0.1:49321/stream/bili_hires_tok",
            "codec": "flac",
            "actual_quality": "hires",
            "badge_text": "B站 Hi-Res FLAC",
            "source": "bili",
            "source_label": "哔哩哔哩",
            "headers": {"Referer": "https://www.bilibili.com/"},
            "duration_s": 269,
        },
    )

    hub = FreeMusicHub(
        registry=_EmptyRegistry(),
        gateway=_Rs02QingGateway(),
        cache_path=tmp_path / "covers.json",
        hydrate_covers=False,
        verify_streams=True,
    )
    # GDStudio returns a 481KB NetEase 30s VIP preview
    hub._http_json_get = lambda url, **_kw: {  # type: ignore[method-assign]
        "url": "https://m801.music.126.net/vip_preview_481kb.mp3",
        "br": 999,
    }

    probed: list[str] = []

    def _fake_probe(url: str, *, headers=None, min_bytes=None, timeout=2.5):
        _ = (headers, timeout)
        probed.append(url)
        if "vip_preview_481kb" in url:
            return False, {"total_bytes": 492_544, "codec": "mp3", "status": 206}
        if url.startswith("http://127.0.0.1:49321/stream/"):
            return True, {"total_bytes": 42_000_000, "codec": "flac", "status": 206}
        return False, {"total_bytes": 0, "codec": "", "status": 404}

    hub._probe_audio_url = _fake_probe  # type: ignore[method-assign]

    tr = FreeMusicTrack("wy:186016", "wy", "186016", "晴天", "周杰伦", duration_s=269)
    stream = hub.resolve_stream(tr, quality="hires")

    assert stream.url == "http://127.0.0.1:49321/stream/bili_hires_tok"
    assert stream.source == "bili"
    assert stream.codec == "flac"
    assert stream.actual_quality == "hires"
    assert stream.headers == {"Referer": "https://www.bilibili.com/"}
    # RS02 was rejected BEFORE probing; 481KB preview was rejected BY probing and NEVER returned!
    assert not any("RS02" in u for u in probed)
    assert any("vip_preview_481kb" in u for u in probed)


def test_lossless_router_blocks_trial_clips_and_481kb_streams() -> None:
    router = HedgedLosslessResolver(hedge_delay_s=0.01, default_timeout_s=1.0)
    rs02_stream = ResolvedStream("http://ws.stream.qqmusic.qq.com/RS02abc.mp3", "lossless", "FLAC", "flac", "qq", "QQ音乐")
    vip_481_dict = {"url": "https://m801.music.126.net/vip30s.flac", "codec": "flac", "actual_quality": "lossless", "total_bytes": 492_544}
    full_stream = ResolvedStream("https://m801.music.126.net/real_full.flac", "hires", "Hi-Res · FLAC", "flac", "wy", "网易云")

    assert is_rejected_trial_stream(rs02_stream) is True
    assert is_rejected_trial_stream(vip_481_dict) is True
    assert is_stream_lossless(rs02_stream) is False
    assert is_stream_lossless(vip_481_dict) is False

    best_ll, best_ly = router.race_lossless(
        [
            ClusterCandidate("bad_rs02", lambda _s=None: rs02_stream, priority=0),
            ClusterCandidate("bad_481kb", lambda _s=None: vip_481_dict, priority=1),
            ClusterCandidate("good_full", lambda _s=None: full_stream, priority=2),
        ],
        requested_tier="hires",
    )
    assert best_ll is full_stream
    assert best_ly is None

    # When ONLY trial clips are returned, router returns (None, None) — never leaks a trial clip!
    only_ll, only_ly = router.race_lossless(
        [
            ClusterCandidate("bad_rs02", lambda _s=None: rs02_stream, priority=0),
            ClusterCandidate("bad_481kb", lambda _s=None: vip_481_dict, priority=1),
        ],
        requested_tier="hires",
    )
    assert only_ll is None and only_ly is None


# ============================================================================
# 3. Fast Per-Host 60s Circuit Breakers (521 / 401 / 407 / Timeout)
# ============================================================================


def test_dead_gateways_521_401_407_timeout_trip_60s_breakers_and_skip_subsequent_tracks_fast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert GATEWAY_FAILURE_COOLDOWN_S == pytest.approx(60.0)

    gd_hits = 0
    imeto_hits = 0
    haitang_hits = 0
    kw_hits = 0

    class _SlowTimeoutQing(QingGateway):
        def __init__(self):
            super().__init__(opener=SimpleNamespace(open=lambda *_a, **_kw: None))

        def resolve(self, *_a, **_kw):
            nonlocal haitang_hits
            haitang_hits += 1
            raise QingGatewayError("网关请求超时")

    def _gd_521(url: str, **_kw):
        nonlocal gd_hits
        gd_hits += 1
        raise HTTPError(url, 521, "Web Server Is Down", {}, None)

    class _Meting401Opener:
        def open(self, req, timeout=None):
            nonlocal imeto_hits
            _ = timeout
            u = req.full_url
            if IMETO_HOST in u:
                imeto_hits += 1
                raise HTTPError(u, 401, "Unauthorized", {}, None)
            if "qijieya.cn" in u:
                raise HTTPError(u, 403, "Forbidden", {}, None)
            if "injahow.cn" in u:
                raise HTTPError(u, 502, "Bad Gateway", {}, None)
            raise AssertionError(f"Unexpected URL: {u}")

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_h: _Meting401Opener())

    class _Kuwo407Registry:
        def providers(self):
            def _kw_search(*_a, **_kw):
                nonlocal kw_hits
                kw_hits += 1
                raise HTTPError("https://mobi.kuwo.cn/search", 407, "Proxy Authentication Required", {}, None)

            return [SimpleNamespace(info=SimpleNamespace(id="qing_kw"), search=_kw_search)]

    _inject_fake_module(
        monkeypatch,
        "cozone.core.music_ytdlp_fallback",
        resolve_via_universal_fallback=lambda title, artist="", **_kw: {
            "url": f"https://rr1---sn-demo.googlevideo.com/audio/{title}.m4a",
            "codec": "m4a",
            "actual_quality": "exhigh",
            "badge_text": "全网音频 · M4A",
            "source": "youtube",
            "source_label": "YouTube 音频",
            "headers": {},
        },
    )

    hub = FreeMusicHub(
        registry=_Kuwo407Registry(),
        gateway=_SlowTimeoutQing(),
        cache_path=tmp_path / "covers.json",
        hydrate_covers=False,
        verify_streams=False,
    )
    hub._http_json_get = _gd_521  # type: ignore[method-assign]

    # Song 1: hits each dead gateway ONCE, trips all 4 per-host 60s breakers, still rescues via universal fallback!
    tr1 = FreeMusicTrack("wy:186016", "wy", "186016", "晴天", "周杰伦", duration_s=269)
    res1 = hub.resolve_stream(tr1, quality="lossless")
    assert res1.source == "youtube"
    assert haitang_hits == 1
    assert gd_hits == 1, "GDStudio 521 must trip and break br_ladder on first hit!"
    assert imeto_hits == 1
    assert kw_hits == 1
    assert is_music_node_tripped(HAITANGW_HOST) is True
    assert is_music_node_tripped(GDSTUDIO_HOST) is True
    assert is_music_node_tripped(IMETO_HOST) is True
    assert is_music_node_tripped(KUWO_SEARCH_HOST) is True

    # Song 2: ALL 4 dead gateways are skipped instantaneously (0 new calls, well under < 1.5s!)
    tr2 = FreeMusicTrack("wy:185811", "wy", "185811", "七里香", "周杰伦", duration_s=299)
    t0 = time.perf_counter()
    res2 = hub.resolve_stream(tr2, quality="lossless")
    elapsed_s = time.perf_counter() - t0

    assert res2.source == "youtube"
    assert elapsed_s < 0.25, f"Circuit-broken second track took {elapsed_s:.3f}s (expected << 1.5s)"
    assert haitang_hits == 1
    assert gd_hits == 1
    assert imeto_hits == 1
    assert kw_hits == 1

    # Verify 60s cooldown expiry cleanly re-enables hosts
    from cozone.core import qing_music_provider as qing_mod

    base_now = time.monotonic()
    monkeypatch.setattr(qing_mod.time, "monotonic", lambda: base_now + 59.0)
    assert is_music_node_tripped(GDSTUDIO_HOST) is True
    assert is_music_node_tripped(IMETO_HOST) is True
    assert is_music_node_tripped(KUWO_SEARCH_HOST) is True

    monkeypatch.setattr(qing_mod.time, "monotonic", lambda: base_now + 61.0)
    assert is_music_node_tripped(GDSTUDIO_HOST) is False
    assert is_music_node_tripped(IMETO_HOST) is False
    assert is_music_node_tripped(KUWO_SEARCH_HOST) is False


def test_http_raw_get_trips_breaker_on_521_401_407_and_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    hub = FreeMusicHub(registry=_EmptyRegistry(), cache_path=tmp_path / "covers.json", hydrate_covers=False)

    for url, exc in (
        ("https://music-api.gdstudio.xyz/api.php?types=url", HTTPError("u", 521, "Down", {}, None)),
        ("https://api.i-meto.com/meting/api?server=netease", HTTPError("u", 401, "Unauth", {}, None)),
        ("https://mobi.kuwo.cn/r.s?all=test", HTTPError("u", 407, "GeoBlock", {}, None)),
        ("https://music.haitangw.cc/ping", URLError(TimeoutError("timed out"))),
    ):
        class _ErrOpener:
            def open(self, _req, timeout=None, _exc=exc):
                _ = timeout
                raise _exc

        monkeypatch.setattr(urllib.request, "build_opener", lambda *_h, _o=_ErrOpener(): _o)
        with pytest.raises(Exception):
            hub._http_raw_get(url, timeout=1.0)
        assert is_music_node_tripped(url) is True


# ============================================================================
# 4. Live Cluster Priority & Universal Fallback Cascade (SSRF-Safe)
# ============================================================================


def test_live_cluster_priority_wins_before_qing_gdstudio_and_meting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    call_log: list[str] = []

    class _TrackingQing(QingGateway):
        def __init__(self):
            super().__init__(opener=SimpleNamespace(open=lambda *_a, **_kw: None))

        def resolve(self, *_a, **_kw):
            call_log.append("qing")
            return {"url": "https://cdn.example/qing.flac"}

    def _live_cluster(title, artist="", *, source="", rid="", quality="hires", proxy=None, stop=None):
        _ = (proxy, stop)
        call_log.append(f"live_cluster:{source}:{rid}:{quality}")
        return {
            "url": "https://kw-lw.kuwo.cn/oiapi_30mb_real.flac",
            "codec": "flac",
            "actual_quality": "hires",
            "badge_text": "Hi-Res · 24bit FLAC",
            "source": "kw",
            "source_label": "酷我无损",
            "headers": {"User-Agent": "COZONE"},
            "total_bytes": 31_457_280,
        }

    _inject_fake_module(
        monkeypatch,
        "cozone.core.music_live_clusters",
        MIN_FULL_TRACK_BYTES=1_200_000,
        is_trial_or_invalid_stream_url=lambda _u: False,
        verify_full_audio_stream=lambda *_a, **_kw: (True, {"total_bytes": 31_457_280, "codec": "flac", "status": 206}),
        resolve_via_live_lossless_clusters=_live_cluster,
    )

    hub = FreeMusicHub(
        registry=_EmptyRegistry(),
        gateway=_TrackingQing(),
        cache_path=tmp_path / "covers.json",
        hydrate_covers=False,
    )
    hub._http_json_get = lambda *_a, **_kw: call_log.append("gdstudio") or {}  # type: ignore[method-assign]

    tr = FreeMusicTrack("qq:0039MnYb0qxYhV", "qq", "0039MnYb0qxYhV", "晴天", "周杰伦", duration_s=269)
    stream = hub.resolve_stream(tr, quality="hires")

    assert stream.url == "https://kw-lw.kuwo.cn/oiapi_30mb_real.flac"
    assert stream.actual_quality == "hires"
    assert stream.codec == "flac"
    assert stream.headers == {"User-Agent": "COZONE"}
    assert call_log == ["live_cluster:qq:0039MnYb0qxYhV:hires"]


def test_universal_fallback_rejects_ssrf_private_ip_while_allowing_ephemeral_loopback_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Poisoned universal fallback returning AWS metadata IP -> MUST fail closed!
    _inject_fake_module(
        monkeypatch,
        "cozone.core.music_ytdlp_fallback",
        resolve_via_universal_fallback=lambda *_a, **_kw: {
            "url": "http://169.254.169.254/latest/meta-data/audio.mp3",
            "codec": "mp3",
            "actual_quality": "exhigh",
            "source": "yt_dlp",
        },
    )
    hub = FreeMusicHub(
        registry=_EmptyRegistry(),
        gateway=_DeadQingGateway(),
        cache_path=tmp_path / "covers.json",
        hydrate_covers=False,
        verify_streams=False,
    )
    hub._http_json_get = lambda *_a, **_kw: {}  # type: ignore[method-assign]
    tr = FreeMusicTrack("seed:pop:01", "seed", "seed_pop_01", "Ditto", "NewJeans", duration_s=185)
    with pytest.raises(PlaybackError):
        hub.resolve_stream(tr, quality="lossless")

    # Trusted local Bilibili header loopback proxy on 127.0.0.1:<ephemeral>=1024..65535 -> ALLOWED!
    _inject_fake_module(
        monkeypatch,
        "cozone.core.music_ytdlp_fallback",
        resolve_via_universal_fallback=lambda *_a, **_kw: {
            "url": "http://127.0.0.1:54321/stream/bili_tok_xyz",
            "codec": "flac",
            "actual_quality": "hires",
            "badge_text": "B站 Hi-Res FLAC",
            "source": "bili",
            "source_label": "哔哩哔哩",
            "headers": {"Referer": "https://www.bilibili.com/"},
        },
    )
    stream = hub.resolve_stream(tr, quality="hires")
    assert stream.url == "http://127.0.0.1:54321/stream/bili_tok_xyz"
    assert stream.headers == {"Referer": "https://www.bilibili.com/"}
    assert stream.codec == "flac"


# ============================================================================
# 5. Zero Automatic Netdisk Probing in Normal Playback (allow_netdisk_probe=False)
# ============================================================================


def test_zero_automatic_netdisk_probing_in_normal_playback_and_explicit_opt_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    netdisk_calls: list[dict[str, object]] = []
    explicit_flags: list[bool] = []

    def _cnhifi_netdisk_resolver(track, quality="hires", *, stop=None, explicit_cnhifi_request=False):
        _ = stop
        netdisk_calls.append({"title": track.title, "quality": quality})
        explicit_flags.append(bool(explicit_cnhifi_request))
        return {
            "url": "http://127.0.0.1:44444/audio/master_24_192.flac",
            "codec": "flac",
            "actual_quality": "dsd_master",
            "badge_text": "CNHiFi 24bit/192kHz",
            "source": "cnhifi",
        }

    # Verify detection across page_music.py's exact name, bridge callbacks, and netdisk names
    bridge = CnHifiDirectMasterBridge(include_offline_showcase=True)
    assert is_netdisk_probe_resolver("cnhifi_direct_master", _cnhifi_netdisk_resolver) is True
    assert is_netdisk_probe_resolver("any_custom_name", bridge.as_lossless_resolver()) is True
    assert is_netdisk_probe_resolver("baidu_pan_probe", lambda *_a: None) is True
    assert is_netdisk_probe_resolver("quark_master", lambda *_a: None) is True
    assert is_netdisk_probe_resolver("115_stream", lambda *_a: None) is True
    assert is_netdisk_probe_resolver("local_flac_cache", lambda *_a: None) is False

    # Register globally just like page_music.py does, plus a second instance netdisk resolver
    FreeMusicHub.register_extra_lossless_resolver("cnhifi_direct_master", _cnhifi_netdisk_resolver, priority=50)
    hub = FreeMusicHub(
        registry=_EmptyRegistry(),
        gateway=_DeadQingGateway(),
        cache_path=tmp_path / "covers.json",
        hydrate_covers=False,
        verify_streams=False,
    )
    hub.register_extra_lossless_resolver("baidu_pan_direct", _cnhifi_netdisk_resolver, priority=10)
    hub._http_json_get = lambda url, **_kw: (  # type: ignore[method-assign]
        {"url": "https://m801.music.126.net/normal_online_flac.flac", "br": 1411}
        if "br=999" in url
        else {}
    )

    tr = FreeMusicTrack("wy:211277", "wy", "211277", "渡口", "蔡琴", duration_s=209)

    # Default playback (allow_netdisk_probe=False): ZERO calls to netdisk resolvers!
    stream_normal = hub.resolve_stream(tr, quality="dsd_master")
    assert netdisk_calls == [], "Normal Music Hall playback must NEVER trigger netdisk probing!"
    assert stream_normal.url == "https://m801.music.126.net/normal_online_flac.flac"

    # Synthetic radio/seed track with default allow_netdisk_probe=False: also ZERO netdisk calls!
    _inject_fake_module(
        monkeypatch,
        "cozone.core.music_live_clusters",
        MIN_FULL_TRACK_BYTES=1_200_000,
        is_trial_or_invalid_stream_url=lambda _u: False,
        resolve_via_live_lossless_clusters=lambda *_a, **_kw: {
            "url": "https://m801.music.126.net/radio_live_cluster.flac",
            "codec": "flac",
            "actual_quality": "lossless",
            "source": "wy",
            "total_bytes": 28_000_000,
        },
    )
    radio_tr = FreeMusicTrack("radio:1", "radio", "radio_vocal_01", "渡口", "蔡琴", duration_s=209)
    stream_radio = hub.resolve_stream(radio_tr, quality="hires")
    assert netdisk_calls == [], "Radio playback must NEVER trigger netdisk probing!"
    assert stream_radio.url == "https://m801.music.126.net/radio_live_cluster.flac"

    # Explicit opt-in (allow_netdisk_probe=True): invokes netdisk resolver with explicit_cnhifi_request=True!
    stream_opt_in = hub.resolve_stream(tr, quality="dsd_master", allow_netdisk_probe=True)
    assert len(netdisk_calls) >= 1
    assert all(explicit_flags)
    assert stream_opt_in.url == "http://127.0.0.1:44444/audio/master_24_192.flac"
    assert stream_opt_in.actual_quality == "dsd_master"


# ============================================================================
# 6. ResolvedStream Backward Compatibility, Headers & UTF-8 LF Hygiene
# ============================================================================


def test_resolved_stream_headers_compat_subclassing_and_file_hygiene() -> None:
    s1 = ResolvedStream("https://cdn.example/a.flac", "lossless", "无损 FLAC", "flac", "wy", "网易云")
    s2 = ResolvedStream("https://cdn.example/b.flac", "hires", "Hi-Res · FLAC", "flac", "qq", "QQ音乐", True)
    assert s1.fallback_used is False and s1.headers == {}
    assert s2.fallback_used is True and s2.headers == {}
    assert s1.headers is not s2.headers  # Independent default_factory dicts
    assert isinstance(hash(s1), int)

    s3 = ResolvedStream(
        "http://127.0.0.1:50000/stream/tok",
        "hires",
        "B站 Hi-Res",
        "flac",
        "bili",
        "哔哩哔哩",
        True,
        headers={"Referer": "https://www.bilibili.com/"},
    )
    assert s3.headers == {"Referer": "https://www.bilibili.com/"}

    # CnHifiResolvedStream subclass remains 100% compatible and hashable
    cn = CnHifiResolvedStream(
        url="http://127.0.0.1:41999/master.dsf",
        actual_quality="dsd_master",
        badge_text="DSD64",
        codec="dsd",
        source="cnhifi",
        source_label="CNHiFi 母带",
        headers=(("Referer", "https://www.cnhifi.com/"),),
    )
    assert isinstance(cn, ResolvedStream)
    assert isinstance(hash(cn), int)
    assert cn.headers == (("Referer", "https://www.cnhifi.com/"),)

    # UTF-8 LF hygiene on all R03 owned files
    for fp in (Path(hub_mod.__file__).resolve(), Path(router_mod.__file__).resolve(), Path(__file__).resolve()):
        raw = fp.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM in {fp.name}"
        assert b"\r\n" not in raw, f"CRLF line endings in {fp.name}"
        raw.decode("utf-8")
