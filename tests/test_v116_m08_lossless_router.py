"""COZONE v1.1.6 M08 verification suite — Multi-Cluster Hedged Lossless Router,
44s QingGateway Timeout Fix, Meting Lossy-Inversion Fix & 24-Genre Curated Catalog.

All tests run strictly offline (enforced via autouse socket guard).
"""
from __future__ import annotations

import json
import socket
import threading
import time
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
import urllib.request

import pytest

from cozone.core import free_music_hub as hub_mod
from cozone.core.aggregation_models import CatalogItem
from cozone.core.free_music_hub import (
    FreeMusicHub,
    FreeMusicTrack,
    FreePlaylistCard,
    HIFI_QUALITY_TIERS,
    MUSIC_GENRE_TAXONOMY,
    QUALITY_TIERS,
    ResolvedStream,
    _CURATED_CARDS,
    _GDSTUDIO_SOURCE_MAP,
    _QUALITY_LADDERS,
    is_music_node_tripped,
    music_genre_taxonomy,
    reset_music_node_breakers,
)
from cozone.core.music_lossless_router import (
    ClusterCandidate,
    HedgedLosslessResolver,
    clear_extra_lossless_resolvers,
    is_stream_lossless,
)
from cozone.core.music_playback import PlaybackError
from cozone.core.qing_gateway import QingGateway, QingGatewayError
from cozone.core.qing_music_provider import HAITANGW_HOST, reset_qing_circuit_breakers


@pytest.fixture(autouse=True)
def _isolated_offline_env(monkeypatch: pytest.MonkeyPatch):
    """Block all real network I/O and reset breakers + global extra resolvers per test."""

    def _forbid_network(*args, **kwargs):
        raise AssertionError(f"M08 offline test attempted real socket/DNS call: {args!r}")

    monkeypatch.setattr(socket, "create_connection", _forbid_network)
    monkeypatch.setattr(socket, "getaddrinfo", _forbid_network)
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
    def __init__(self, items_by_provider: dict[str, list[CatalogItem]]):
        self._provs = [
            SimpleNamespace(
                info=SimpleNamespace(id=pid),
                search=lambda q, *_a, _items=items, **_kw: SimpleNamespace(items=list(_items)),
            )
            for pid, items in items_by_provider.items()
        ]

    def providers(self):
        return list(self._provs)


# ============================================================================
# 1. 5-Tier Audiophile Quality Ladder & dsd_master Resolution
# ============================================================================


def test_5tier_audiophile_quality_ladder_preserves_legacy_and_exports_hifi_tiers() -> None:
    # Legacy 4-tier QUALITY_TIERS contract (tests/test_v085_pearl_and_music.py) stays intact
    assert [t[0] for t in QUALITY_TIERS] == ["standard", "exhigh", "lossless", "hires"]

    # Full 5-tier audiophile ladder adds dsd_master cleanly
    assert [t[0] for t in HIFI_QUALITY_TIERS] == [
        "standard",
        "exhigh",
        "lossless",
        "hires",
        "dsd_master",
    ]
    assert HIFI_QUALITY_TIERS[-1] == ("dsd_master", "臻品母带 / DSD", "Master")

    assert _QUALITY_LADDERS["dsd_master"] == ("jymaster", "hires", "lossless", "exhigh", "standard")
    assert _QUALITY_LADDERS["jymaster"] == ("jymaster", "hires", "lossless", "exhigh", "standard")
    assert _QUALITY_LADDERS["hires"] == ("hires", "lossless", "exhigh", "standard")


def test_dsd_master_ladder_resolves_jymaster_hires_lossless_in_order(tmp_path) -> None:
    tried: list[str] = []

    class _LadderGateway:
        def __init__(self, hit_tier: str):
            self._hit = hit_tier

        def resolve(self, source: str, rid: str, tier: str, **_kw):
            tried.append(tier)
            if tier == self._hit:
                return {"url": f"https://cdn.example.org/{source}_{rid}_{tier}.flac"}
            return {}

    tr = FreeMusicTrack("wy:211277", "wy", "211277", "渡口", "蔡琴")

    # Case 1: jymaster succeeds immediately
    tried.clear()
    hub1 = FreeMusicHub(registry=_EmptyRegistry(), gateway=_LadderGateway("jymaster"), cache_path=tmp_path / "c1.json", hydrate_covers=False)
    s1 = hub1.resolve_stream(tr, quality="dsd_master")
    assert tried == ["jymaster"]
    assert s1.actual_quality == "jymaster"
    assert s1.codec == "flac"

    # Case 2: jymaster misses -> falls smoothly to hires
    tried.clear()
    hub2 = FreeMusicHub(registry=_EmptyRegistry(), gateway=_LadderGateway("hires"), cache_path=tmp_path / "c2.json", hydrate_covers=False)
    s2 = hub2.resolve_stream(tr, quality="dsd_master")
    assert tried == ["jymaster", "hires"]
    assert s2.actual_quality == "hires"
    assert s2.codec == "flac"

    # Case 3: jymaster + hires miss -> falls smoothly to lossless
    tried.clear()
    hub3 = FreeMusicHub(registry=_EmptyRegistry(), gateway=_LadderGateway("lossless"), cache_path=tmp_path / "c3.json", hydrate_covers=False)
    s3 = hub3.resolve_stream(tr, quality="dsd_master")
    assert tried == ["jymaster", "hires", "lossless"]
    assert s3.actual_quality == "lossless"
    assert s3.codec == "flac"


# ============================================================================
# 2. Bug A: QingGateway Timeout Trips HAITANGW_HOST on First Miss (<2s, no 44s cascade)
# ============================================================================


def test_bug_a_qing_gateway_timeout_trips_haitangw_on_first_miss_under_2s(tmp_path) -> None:
    gateway_resolve_calls: list[tuple[str, str]] = []

    class _TimeoutQingGateway(QingGateway):
        def __init__(self):
            super().__init__(opener=SimpleNamespace(open=lambda *_a, **_kw: None))

        def resolve(self, source, rid, level, *, cancel=None, timeout=12.0, fresh=False):
            _ = (cancel, timeout, fresh)
            gateway_resolve_calls.append((source, level))
            raise QingGatewayError("网关请求超时")

    reg = _StaticRegistry(
        {
            "qing_tx": [CatalogItem("qing_tx", "003Oe15h0xi0z5", "music", "渡口", creators=("蔡琴",))],
            "qing_wy": [CatalogItem("qing_wy", "211277", "music", "渡口", creators=("蔡琴",))],
            "qing_kw": [CatalogItem("qing_kw", "990011", "music", "渡口", creators=("蔡琴",))],
            "qing_kg": [CatalogItem("qing_kg", "kghash01", "music", "渡口", creators=("蔡琴",))],
        }
    )
    hub = FreeMusicHub(
        registry=reg,
        gateway=_TimeoutQingGateway(),
        cache_path=tmp_path / "covers.json",
        hydrate_covers=False,
    )
    hub._http_json_get = lambda url, **_kw: (  # type: ignore[method-assign]
        {"url": "https://cdn.example.org/ferry_999.flac", "br": 1411}
        if "br=999" in url
        else {}
    )

    tr = FreeMusicTrack("qq:003Oe15h0xi0z5", "qq", "003Oe15h0xi0z5", "渡口", "蔡琴")
    assert is_music_node_tripped(HAITANGW_HOST) is False

    t0 = time.perf_counter()
    stream1 = hub.resolve_stream(tr, quality="dsd_master")
    elapsed1 = time.perf_counter() - t0

    # Tripped immediately on FIRST miss (only 1 QingGateway call, zero 44s cascade!)
    assert gateway_resolve_calls == [("qq", "jymaster")]
    assert is_music_node_tripped(HAITANGW_HOST) is True
    assert elapsed1 < 2.0
    assert stream1.url == "https://cdn.example.org/ferry_999.flac"
    assert stream1.actual_quality == "hires"
    assert stream1.codec == "flac"

    # Subsequent call skips HAITANGW_HOST completely in < 5ms
    t1 = time.perf_counter()
    stream2 = hub.resolve_stream(tr, quality="lossless")
    elapsed2_ms = (time.perf_counter() - t1) * 1000.0
    assert len(gateway_resolve_calls) == 1
    assert elapsed2_ms < 5.0
    assert stream2.url == "https://cdn.example.org/ferry_999.flac"
    assert stream2.actual_quality == "lossless"


@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: QingGatewayError("网关请求超时"),
        lambda: QingGatewayError("无法连接青听音乐网关（TimeoutError）"),
        lambda: TimeoutError("The read operation timed out"),
        lambda: QingGatewayError("upstream socket timeout"),
    ],
)
def test_bug_a_all_timeout_error_variants_trip_haitangw_and_break_tier_loop(tmp_path, exc_factory) -> None:
    calls = 0

    class _TimeoutGw(QingGateway):
        def __init__(self):
            super().__init__(opener=SimpleNamespace(open=lambda *_a, **_kw: None))

        def resolve(self, *_a, **_kw):
            nonlocal calls
            calls += 1
            raise exc_factory()

    hub = FreeMusicHub(
        registry=_EmptyRegistry(),
        gateway=_TimeoutGw(),
        cache_path=tmp_path / "covers.json",
        hydrate_covers=False,
    )
    resolved, err = hub._try_resolve_on_source(
        hub._get_gateway(),
        "wy",
        "211277",
        ("jymaster", "hires", "lossless", "exhigh", "standard"),
    )
    assert resolved is None
    assert err
    assert calls == 1, f"Expected immediate break after 1 tier attempt, got {calls}"
    assert is_music_node_tripped(HAITANGW_HOST) is True


# ============================================================================
# 3. Bug B: Lossless GDStudio br=999 ALWAYS Beats Lossy Meting MP3
# ============================================================================


def test_bug_b_gdstudio_br999_flac_beats_meting_mp3_even_when_haitangw_not_tripped(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even when HAITANGW_HOST fails with generic OSError (not 403) or times out, GDStudio FLAC wins before Meting."""
    meting_calls: list[str] = []

    class _DeadQingOpener:
        def open(self, *_a, **_kw):
            raise OSError("connection reset by peer")

    class _TrackingMetingOpener:
        def open(self, req, timeout=None):
            _ = timeout
            meting_calls.append(req.full_url)
            raise HTTPError(
                req.full_url,
                302,
                "Found",
                {"Location": "https://m701.music.126.net/lossy_meting_320.mp3"},
                None,
            )

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_h: _TrackingMetingOpener())

    hub = FreeMusicHub(
        registry=_EmptyRegistry(),
        gateway=QingGateway(opener=_DeadQingOpener()),
        cache_path=tmp_path / "covers.json",
        hydrate_covers=False,
    )
    hub._http_json_get = lambda url, **_kw: (  # type: ignore[method-assign]
        {"url": "https://m801.music.126.net/studio_999.flac", "br": 1411}
        if "br=999" in url
        else {}
    )

    tr = FreeMusicTrack("wy:211277", "wy", "211277", "渡口", "蔡琴")

    for req_tier, expect_q in (("dsd_master", "hires"), ("hires", "hires"), ("lossless", "lossless")):
        reset_music_node_breakers()
        meting_calls.clear()
        stream = hub.resolve_stream(tr, quality=req_tier)
        assert stream.url == "https://m801.music.126.net/studio_999.flac"
        assert stream.actual_quality == expect_q
        assert stream.codec == "flac"
        assert meting_calls == [], f"Lossy Meting must NEVER hijack {req_tier} before GDStudio br=999!"


def test_bug_b_qing_silent_mp3_downgrade_still_prefers_gdstudio_flac(tmp_path) -> None:
    """If QingGateway silently returns an MP3 on a lossless request, GDStudio br=999 FLAC still wins."""

    class _DowngradingQingGateway(QingGateway):
        def __init__(self):
            super().__init__(opener=SimpleNamespace(open=lambda *_a, **_kw: None))

        def resolve(self, *_a, **_kw):
            return {"url": "https://m701.music.126.net/M800_downgraded.mp3"}

    hub = FreeMusicHub(
        registry=_EmptyRegistry(),
        gateway=_DowngradingQingGateway(),
        cache_path=tmp_path / "covers.json",
        hydrate_covers=False,
    )
    hub._http_json_get = lambda url, **_kw: (  # type: ignore[method-assign]
        {"url": "https://m801.music.126.net/true_lossless.flac", "br": 999}
        if "br=999" in url
        else {}
    )

    tr = FreeMusicTrack("wy:211277", "wy", "211277", "渡口", "蔡琴")
    stream = hub.resolve_stream(tr, quality="lossless")
    assert stream.url == "https://m801.music.126.net/true_lossless.flac"
    assert stream.actual_quality == "lossless"
    assert stream.codec == "flac"


def test_bug_b_lossy_meting_fallback_runs_only_after_all_lossless_clusters_miss(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    call_order: list[str] = []

    class _DeadQingOpener:
        def open(self, *_a, **_kw):
            call_order.append("qing")
            raise TimeoutError("timed out")

    class _OkMetingOpener:
        def open(self, req, timeout=None):
            _ = timeout
            call_order.append("meting")
            raise HTTPError(
                req.full_url,
                302,
                "Found",
                {"Location": "https://m701.music.126.net/fallback_320.mp3"},
                None,
            )

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_h: _OkMetingOpener())

    hub = FreeMusicHub(
        registry=_EmptyRegistry(),
        gateway=QingGateway(opener=_DeadQingOpener()),
        cache_path=tmp_path / "covers.json",
        hydrate_covers=False,
    )

    def _gd_miss(url: str, **_kw):
        qs = parse_qs(urlsplit(url).query)
        call_order.append(f"gd:{qs['br'][0]}")
        return {}

    hub._http_json_get = _gd_miss  # type: ignore[method-assign]

    tr = FreeMusicTrack("wy:211277", "wy", "211277", "渡口", "蔡琴")
    stream = hub.resolve_stream(tr, quality="hires")
    assert stream.url == "https://m701.music.126.net/fallback_320.mp3"
    assert stream.actual_quality == "exhigh"
    # GDStudio 999 & 740 ran STRICTLY BEFORE Meting!
    assert call_order.index("gd:999") < call_order.index("meting")
    assert call_order.index("gd:740") < call_order.index("meting")


def test_gdstudio_expanded_sources_migu_tidal_qobuz_and_br999_hires_tagging(tmp_path) -> None:
    assert _GDSTUDIO_SOURCE_MAP["mg"] == "migu"
    assert _GDSTUDIO_SOURCE_MAP["tidal"] == "tidal"
    assert _GDSTUDIO_SOURCE_MAP["qobuz"] == "qobuz"
    assert _GDSTUDIO_SOURCE_MAP["qq"] == "tencent"
    assert _GDSTUDIO_SOURCE_MAP["wy"] == "netease"
    assert _GDSTUDIO_SOURCE_MAP["kw"] == "kuwo"

    seen_sources: list[str] = []

    def _fake_gd(url: str, **_kw):
        qs = parse_qs(urlsplit(url).query)
        src = qs["source"][0]
        br = qs["br"][0]
        seen_sources.append(f"{src}:{br}")
        if src == "qobuz" and br == "999":
            return {"url": "https://cdn.qobuz.example/master_24_192.flac", "br": 2400}
        if src == "tidal" and br == "999":
            return {"url": "https://cdn.tidal.example/hires_24_96.flac", "br": 1920}
        if src == "migu" and br == "999":
            return {"url": "https://cdn.migu.example/zq24.flac", "br": 1411}
        if src == "tencent" and br == "999":
            return {"url": "https://cdn.qq.example/downgraded.mp3", "br": 320}
        return {}

    hub = FreeMusicHub(
        registry=_EmptyRegistry(),
        gateway=QingGateway(opener=SimpleNamespace(open=lambda *_a, **_kw: (_ for _ in ()).throw(TimeoutError("t")))),
        cache_path=tmp_path / "covers.json",
        hydrate_covers=False,
    )
    hub._http_json_get = _fake_gd  # type: ignore[method-assign]

    # Qobuz br=999 under dsd_master -> tagged hires
    s_qobuz = hub.resolve_stream(FreeMusicTrack("qobuz:qb01", "qobuz", "qb01", "Time", "Hans Zimmer"), quality="dsd_master")
    assert s_qobuz.actual_quality == "hires"
    assert s_qobuz.codec == "flac"

    # TIDAL br=999 under hires -> tagged hires
    s_tidal = hub.resolve_stream(FreeMusicTrack("tidal:td01", "tidal", "td01", "So What", "Miles Davis"), quality="hires")
    assert s_tidal.actual_quality == "hires"
    assert s_tidal.codec == "flac"

    # Migu br=999 under lossless -> tagged lossless (preserves lossless contract!)
    s_migu = hub.resolve_stream(FreeMusicTrack("mg:mg01", "mg", "mg01", "渡口", "蔡琴"), quality="lossless")
    assert s_migu.actual_quality == "lossless"
    assert s_migu.codec == "flac"

    # Silent MP3 downgrade on br=999 must NOT be falsely tagged lossless/hires
    s_down = hub._try_resolve_via_gdstudio("qq", "001abc", "hires", http_get=_fake_gd, lossless_only=False)
    assert s_down is not None
    assert s_down.actual_quality == "exhigh"
    assert s_down.codec == "mp3"
    assert hub._try_resolve_via_gdstudio("qq", "001abc", "hires", http_get=_fake_gd, lossless_only=True) is None


def test_cross_provider_alt_gdstudio_lossless_beats_meting_mp3(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When primary QQ fails lossless, alt Migu/NetEase GDStudio br=999 FLAC still beats Meting MP3."""
    meting_called = False

    class _MetingTrapOpener:
        def open(self, req, timeout=None):
            nonlocal meting_called
            _ = timeout
            meting_called = True
            raise HTTPError(
                req.full_url,
                302,
                "Found",
                {"Location": "https://cdn.example.org/meting_trap.mp3"},
                None,
            )

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_h: _MetingTrapOpener())

    reg = _StaticRegistry(
        {
            "qing_wy": [CatalogItem("qing_wy", "211277", "music", "渡口", creators=("蔡琴",))],
            "qing_mg": [CatalogItem("qing_mg", "mg6001", "music", "渡口", creators=("蔡琴",))],
        }
    )

    class _DeadQing(QingGateway):
        def __init__(self):
            super().__init__(opener=SimpleNamespace(open=lambda *_a, **_kw: None))

        def resolve(self, *_a, **_kw):
            raise QingGatewayError("网关请求超时")

    hub = FreeMusicHub(
        registry=reg,
        gateway=_DeadQing(),
        cache_path=tmp_path / "covers.json",
        hydrate_covers=False,
    )

    def _gd_alt(url: str, **_kw):
        qs = parse_qs(urlsplit(url).query)
        if qs["source"][0] == "migu" and qs["br"][0] == "999":
            return {"url": "https://cdn.migu.example/ferry_24bit.flac", "br": 1920}
        return {}

    hub._http_json_get = _gd_alt  # type: ignore[method-assign]

    stream = hub.resolve_stream(
        FreeMusicTrack("qq:003Oe15h0xi0z5", "qq", "003Oe15h0xi0z5", "渡口", "蔡琴"),
        quality="hires",
    )
    assert stream.url == "https://cdn.migu.example/ferry_24bit.flac"
    assert stream.actual_quality == "hires"
    assert stream.codec == "flac"
    assert meting_called is False


# ============================================================================
# 4. HedgedLosslessResolver: EWMA Telemetry, Hedging, Lossless-First & Extra Hooks
# ============================================================================


def test_hedged_lossless_resolver_prefers_faster_healthy_lossless_cluster() -> None:
    router = HedgedLosslessResolver(hedge_delay_s=0.15)
    # Seed EWMA telemetry: fast healthy cluster vs slow healthy cluster vs failing cluster
    for _ in range(3):
        router.record_outcome("gdstudio:netease", latency_ms=22.0, success=True, lossless=True)
        router.record_outcome("gdstudio:tencent", latency_ms=420.0, success=True, lossless=True)
        router.record_outcome("qing:qq", latency_ms=35.0, success=False, lossless=False, error="503")

    invoked: list[str] = []

    def _make_fn(name: str, url: str):
        def _fn(stop=None):
            _ = stop
            invoked.append(name)
            return ResolvedStream(url, "hires", "Hi-Res · FLAC", "flac", "wy", "网易云", True)
        return _fn

    candidates = [
        ClusterCandidate("qing:qq", _make_fn("qing:qq", "https://a/1.flac"), priority=10),
        ClusterCandidate("gdstudio:tencent", _make_fn("gdstudio:tencent", "https://a/2.flac"), priority=10),
        ClusterCandidate("gdstudio:netease", _make_fn("gdstudio:netease", "https://a/3.flac"), priority=10),
    ]

    ranked = router.rank_clusters(candidates)
    assert [c.cluster for c in ranked] == ["gdstudio:netease", "gdstudio:tencent", "qing:qq"]

    winner = router.resolve_lossless(candidates, requested_tier="hires")
    assert winner is not None
    assert winner.url == "https://a/3.flac"
    # Primary fast healthy cluster won within hedge_delay -> backup never even fired!
    assert invoked == ["gdstudio:netease"]

    snap = router.telemetry_snapshot()
    assert snap["gdstudio:netease"]["lossless_hits"] == 4
    assert snap["qing:qq"]["cooling_down"] is True


def test_hedged_lossless_resolver_hedges_stalling_primary_and_cancels_straggler() -> None:
    router = HedgedLosslessResolver(hedge_delay_s=0.03, default_timeout_s=1.0)
    primary_cancelled = threading.Event()

    def _stalling_primary(stop=None):
        for _ in range(100):
            if callable(stop) and stop():
                primary_cancelled.set()
                return None
            time.sleep(0.01)
        return ResolvedStream("https://slow.example/late.flac", "lossless", "无损 FLAC", "flac", "qq", "QQ音乐")

    def _fast_backup(stop=None):
        _ = stop
        time.sleep(0.01)
        return ResolvedStream("https://fast.example/hedged.flac", "hires", "Hi-Res · FLAC", "flac", "wy", "网易云")

    t0 = time.perf_counter()
    winner = router.resolve_lossless(
        [
            ClusterCandidate("primary", _stalling_primary, priority=0),
            ClusterCandidate("backup", _fast_backup, priority=10),
        ],
        requested_tier="hires",
    )
    elapsed = time.perf_counter() - t0
    assert winner is not None
    assert winner.url == "https://fast.example/hedged.flac"
    assert elapsed < 0.35
    assert primary_cancelled.wait(timeout=0.5)


def test_hedged_lossless_resolver_strict_lossless_first_ignores_fast_lossy_preemption() -> None:
    router = HedgedLosslessResolver(hedge_delay_s=0.01, default_timeout_s=1.0)

    def _fast_lossy(stop=None):
        _ = stop
        return ResolvedStream("https://cdn.example/fast.mp3", "exhigh", "高品 320k", "mp3", "wy", "网易云")

    def _lossless_cluster(stop=None):
        _ = stop
        time.sleep(0.04)
        return ResolvedStream("https://cdn.example/true.flac", "hires", "Hi-Res · FLAC", "flac", "qobuz", "Qobuz Hi-Res")

    best_lossless, best_lossy = router.race_lossless(
        [
            ClusterCandidate("fast_lossy", _fast_lossy, priority=0),
            ClusterCandidate("qobuz_flac", _lossless_cluster, priority=10),
        ],
        requested_tier="hires",
    )
    assert best_lossless is not None
    assert best_lossless.url == "https://cdn.example/true.flac"
    assert is_stream_lossless(best_lossless) is True
    assert best_lossy is not None
    assert best_lossy.codec == "mp3"


def test_hedged_lossless_resolver_bounded_timeout_and_external_stop() -> None:
    router = HedgedLosslessResolver(hedge_delay_s=0.01, default_timeout_s=0.12)

    def _hung_cluster(stop=None):
        for _ in range(100):
            if callable(stop) and stop():
                return None
            time.sleep(0.01)
        return None

    # Bounded wall timeout
    t0 = time.perf_counter()
    res_to = router.resolve_lossless(
        [
            ClusterCandidate("hung_a", _hung_cluster, priority=0),
            ClusterCandidate("hung_b", _hung_cluster, priority=1),
        ],
        timeout_s=0.10,
    )
    elapsed_to = time.perf_counter() - t0
    assert res_to is None
    assert elapsed_to < 0.40
    assert router.cluster_stats("hung_a").timeouts >= 1
    assert router.cluster_stats("hung_a").is_cooling_down() is True

    # External stop aborts quickly
    router.reset_telemetry()
    ext_stop = threading.Event()
    timer = threading.Timer(0.04, ext_stop.set)
    timer.start()
    try:
        t1 = time.perf_counter()
        res_stop = router.resolve_lossless(
            [
                ClusterCandidate("stop_a", _hung_cluster, priority=0),
                ClusterCandidate("stop_b", _hung_cluster, priority=1),
            ],
            stop=ext_stop.is_set,
            timeout_s=2.0,
        )
        elapsed_stop = time.perf_counter() - t1
    finally:
        timer.cancel()
    assert res_stop is None
    assert elapsed_stop < 0.35


def test_hedged_lossless_resolver_clean_miss_does_not_cooldown_specialized_cluster() -> None:
    router = HedgedLosslessResolver(cooldown_threshold=3, cooldown_s=120.0)
    calls = 0

    def _cnhifi_sparse(stop=None):
        nonlocal calls
        _ = stop
        calls += 1
        if calls <= 5:
            return None  # Normal catalog miss (pop tracks not in CNHiFi)
        return ResolvedStream("http://127.0.0.1:41999/master.dsf", "dsd_master", "DSD64", "dsf", "cnhifi", "CNHiFi 母带")

    for _ in range(5):
        assert router.resolve_lossless([ClusterCandidate("extra:cnhifi", _cnhifi_sparse, priority=0)]) is None
        assert router.cluster_stats("extra:cnhifi").is_cooling_down() is False

    hit = router.resolve_lossless([ClusterCandidate("extra:cnhifi", _cnhifi_sparse, priority=0)])
    assert hit is not None
    assert hit.codec == "dsf"


def test_extra_lossless_resolver_cnhifi_instance_and_class_hooks(tmp_path) -> None:
    qing_called = False

    class _TrapQingGateway(QingGateway):
        def __init__(self):
            super().__init__(opener=SimpleNamespace(open=lambda *_a, **_kw: None))

        def resolve(self, *_a, **_kw):
            nonlocal qing_called
            qing_called = True
            raise AssertionError("QingGateway must not be called after CNHiFi extra lossless hit!")

    # 1. Instance-scoped hook returning local music_stream_bridge DSD64 dict
    hub = FreeMusicHub(
        registry=_EmptyRegistry(),
        gateway=_TrapQingGateway(),
        cache_path=tmp_path / "c1.json",
        hydrate_covers=False,
    )

    def _cnhifi_instance_bridge(track, quality, stop=None):
        _ = (quality, stop)
        if "渡口" in track.title:
            return {
                "url": "http://127.0.0.1:41999/stream/ferry_dsd64.dsf",
                "codec": "dsf",
                "is_dsd": True,
                "spec_badge": "DSD64 · 1-bit/2.8MHz",
                "source": "cnhifi",
            }
        return None

    hub.register_extra_lossless_resolver("cnhifi_direct", _cnhifi_instance_bridge, priority=0)
    assert "cnhifi_direct" in hub.list_extra_lossless_resolvers()

    tr = FreeMusicTrack("qq:003Oe15h0xi0z5", "qq", "003Oe15h0xi0z5", "渡口", "蔡琴")
    stream = hub.resolve_stream(tr, quality="dsd_master")
    assert stream.url == "http://127.0.0.1:41999/stream/ferry_dsd64.dsf"
    assert stream.actual_quality == "dsd_master"
    assert stream.codec == "dsf"
    assert stream.source == "cnhifi"
    assert qing_called is False

    assert hub.unregister_extra_lossless_resolver("cnhifi_direct") is True
    assert "cnhifi_direct" not in hub.list_extra_lossless_resolvers()

    # 2. Class-level FreeMusicHub.register_extra_lossless_resolver hook (for M09/M25 wiring)
    def _cnhifi_global_bridge(track, *, stop=None):
        _ = stop
        return SimpleNamespace(
            url="https://cdn.cnhifi.example/album_24bit_192k.flac",
            actual_quality="dsd_master",
            codec="flac",
            spec_badge="24bit/192kHz 母带",
            source="cnhifi",
        )

    FreeMusicHub.register_extra_lossless_resolver("cnhifi_global", _cnhifi_global_bridge, priority=0)
    hub2 = FreeMusicHub(
        registry=_EmptyRegistry(),
        gateway=_TrapQingGateway(),
        cache_path=tmp_path / "c2.json",
        hydrate_covers=False,
    )
    stream2 = hub2.resolve_stream(tr, quality="hires")
    assert stream2.url == "https://cdn.cnhifi.example/album_24bit_192k.flac"
    assert stream2.actual_quality == "dsd_master"
    assert stream2.source == "cnhifi"
    assert FreeMusicHub.unregister_extra_lossless_resolver("cnhifi_global") is True


def test_extra_lossless_resolver_ssrf_blocks_non_loopback_private_ips(tmp_path) -> None:
    hub = FreeMusicHub(
        registry=_EmptyRegistry(),
        gateway=QingGateway(opener=SimpleNamespace(open=lambda *_a, **_kw: (_ for _ in ()).throw(OSError("off")))),
        cache_path=tmp_path / "covers.json",
        hydrate_covers=False,
    )
    hub._http_json_get = lambda *_a, **_kw: {}  # type: ignore[method-assign]

    bad_urls = (
        "http://169.254.169.254/latest/meta-data/master.flac",
        "http://10.0.0.1/internal.dsf",
        "http://192.168.1.10/nas.flac",
        "http://127.0.0.1:80/privileged.flac",
        "http://user:pass@127.0.0.1:41999/secret.dsf",
        "file:///C:/Windows/win.ini",
    )
    tr = FreeMusicTrack("wy:211277", "wy", "211277", "渡口", "蔡琴")
    for bad in bad_urls:
        hub.clear_extra_lossless_resolvers()
        hub.register_extra_lossless_resolver("bad_extra", lambda *_a, _u=bad, **_kw: _u)
        assert hub._normalize_extra_stream("bad_extra", bad, "dsd_master", "cnhifi") is None
        with pytest.raises(PlaybackError):
            hub.resolve_stream(tr, quality="dsd_master")

    # Local ephemeral bridge port >= 1024 on 127.0.0.1 IS allowed
    ok = hub._normalize_extra_stream(
        "cnhifi_bridge",
        "http://127.0.0.1:42100/stream/master.dff",
        "dsd_master",
        "cnhifi",
    )
    assert ok is not None
    assert ok.codec == "dff"
    assert ok.actual_quality == "dsd_master"


# ============================================================================
# 5. Bug C: Curated Cards Cover Hygiene & 24-Genre Curated Catalog
# ============================================================================


def test_bug_c_curated_cards_zero_stale_t003r_or_duplicate_hardcoded_covers() -> None:
    assert len(_CURATED_CARDS) >= 34

    card_ids = [c.card_id for c in _CURATED_CARDS]
    assert len(card_ids) == len(set(card_ids)), "Duplicate card_id found in _CURATED_CARDS"

    non_empty_covers = [c.cover_url for c in _CURATED_CARDS if c.cover_url]
    # Zero broken T003R300x300M000 hardcoded QQ banner covers
    assert not any("T003R300x300M000" in u for u in non_empty_covers)
    # Zero duplicate hardcoded cover URLs
    assert len(non_empty_covers) == len(set(non_empty_covers))

    # All legacy curated card IDs remain intact
    legacy_ids = {
        "qq-hot-top",
        "qq-new-releases",
        "qq-soaring-top",
        "qq-hk-tw-top",
        "qq-mainland-top",
        "qq-global-pop",
        "qq-jpop-top",
        "qq-kpop-top",
        "qq-film-ost",
        "qq-acg-anime",
        "qq-taiwan-top",
        "qq-edm-top",
        "wy-soaring-top",
        "wy-hot-top",
        "wy-new-top",
        "wy-original-top",
        "wy-acg-top",
        "wy-guofeng-top",
        "qq-audiophile-hires",
        "qq-cantopop-nights",
        "qq-mandopop-classics",
        "wy-ost-memories",
        "ia-lma-acoustic-jazz",
        "ia-lma-classic-rock",
        "ia-lma-string-bluegrass",
    }
    assert legacy_ids <= set(card_ids)


def test_bug_c_qq_toplist_prefers_square_top_track_cover_over_t003r_banner(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_payload = {
        "req_0": {
            "data": {
                "data": {
                    "frontPicUrl": "https://y.gtimg.cn/music/photo_new/T003R300x300M000003DRViX1NWBMv.jpg",
                },
                "songInfoList": [
                    {
                        "mid": "003Oe15h0xi0z5",
                        "name": "渡口",
                        "singer": [{"name": "蔡琴"}],
                        "album": {"name": "民歌蔡琴", "mid": "002SoDYY36B375"},
                        "interval": 182,
                    }
                ],
            }
        }
    }
    monkeypatch.setattr(
        hub_mod,
        "fetch_document",
        lambda *_a, **_kw: SimpleNamespace(status=200, body=json.dumps(fake_payload).encode("utf-8")),
    )
    hub = FreeMusicHub(registry=_EmptyRegistry(), cache_path=tmp_path / "covers.json", hydrate_covers=False)
    tracks = hub._load_qq_toplist(3, limit=10, card_id="qq-global-pop")
    assert len(tracks) == 1
    cached = hub._get_cached_cover("qq-global-pop")
    assert cached == "https://y.gtimg.cn/music/photo_new/T002R500x500M000002SoDYY36B375.jpg"
    assert "T003R300x300" not in cached


def test_24_genre_curated_catalog_coverage_and_positional_card_compat(tmp_path) -> None:
    taxonomy = music_genre_taxonomy()
    assert taxonomy == MUSIC_GENRE_TAXONOMY
    assert len(taxonomy) == 24

    genre_ids = [g[0] for g in taxonomy]
    assert len(genre_ids) == len(set(genre_ids))

    # Required key HiFi / audiophile / multi-genre IDs
    required_genres = {
        "audiophile_vocal",
        "dsd_master",
        "classical",
        "jazz",
        "synthwave",
        "city_pop",
        "guofeng",
        "ost_score",
        "rock",
        "folk",
    }
    assert required_genres <= set(genre_ids)

    # Every single one of the 24 genres is covered by at least one curated card!
    covered_genres = {c.genre_id for c in _CURATED_CARDS if c.genre_id}
    assert set(genre_ids) <= covered_genres

    hub = FreeMusicHub(registry=_EmptyRegistry(), cache_path=tmp_path / "covers.json", hydrate_covers=False)
    # Category filtering still works strictly for legacy categories
    hot_cards = hub.featured_cards("hot")
    assert len(hot_cards) >= 4
    assert all(c.category == "hot" for c in hot_cards)

    # Genre filtering works via both featured_cards(genre_id) and featured_cards_by_genre(genre_id)
    for gid in ("classical", "jazz", "synthwave", "city_pop", "guofeng", "rock", "folk", "dsd_master"):
        by_genre = hub.featured_cards_by_genre(gid)
        assert len(by_genre) >= 1
        assert all(c.genre_id == gid for c in by_genre)
        via_featured = hub.featured_cards(gid)
        assert len(via_featured) >= 1
        assert all(c.genre_id == gid for c in via_featured)

    # Positional FreePlaylistCard backward compatibility (5 args and 12 args)
    c5 = FreePlaylistCard("c5", "qq", "Title", "Sub", "hot")
    assert c5.genre_id == ""
    c12 = FreePlaylistCard("c12", "qq", "T", "S", "hot", "", "B", "", "", 0, (), "")
    assert c12.genre_id == ""
