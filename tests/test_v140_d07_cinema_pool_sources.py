"""COZONE Studio v1.4.0 D07 offline verification suite:
1. HTTPAdapter(pool_connections=96, pool_maxsize=96) expansion across
   `cozone/core/cinema_providers.py` and `cozone/core/public_source_session.py`
   (eliminating urllib3 PoolManager LRU TLS evictions under 52-source concurrent searches).
2. `match_playable_routes(..., fast_mode=True, timeout=2.2)` early-return speed on slow
   stragglers, lowest-EWMA-latency prioritization, bounded total wall-clock budget across
   Wave-1/Wave-2/fuzzy fallbacks, and clean separation between fast-mode cache and full
   async backfill cache.
3. Cross-platform MacCMS source hygiene demotion (`DEMOTED_MACCMS_SOURCE_IDS`,
   `DEAD_STREAM_HOST_SUFFIXES`, `SHARED_CDN_GROUPS`) synced from cozone-web without breaking
   the 54-total / 52-enabled built-in source contract, plus self-healing on healthy probes
   and immediate malformed-upstream demotion.
"""
from __future__ import annotations

import inspect
import io
import json
from pathlib import Path
import socket
import threading
import time

import pytest
import requests

from cozone.core import cinema_providers, cinema_sources
from cozone.core import public_source_session as PSS
from cozone.core.cinema_models import CinemaItem, CinemaSource, PlayEpisode, PlayRoute
from cozone.core.cinema_providers import (
    CINEMA_POOL_CONNECTIONS,
    CINEMA_POOL_MAXSIZE,
    MalformedUpstreamError,
    _maccms_item_from_dict,
    _save_disk_source_health,
    close_cinema_http_pools,
    effective_source_latency_ms,
    fetch_cinema_catalog,
    get_source_health,
    match_playable_routes,
    partition_search_waves,
    rank_sources_by_health,
    record_source_health,
    reset_source_health,
    resolver_sources_from,
)
from cozone.core.cinema_sources import (
    DEAD_STREAM_HOST_SUFFIXES,
    DEMOTED_MACCMS_SOURCE_IDS,
    SHARED_CDN_GROUPS,
    default_cinema_sources,
    is_dead_stream_url,
    is_health_entry_demoted,
    is_source_hygiene_demoted,
    load_cached_source_latencies,
)


@pytest.fixture(autouse=True)
def _strict_offline_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Hard barrier against real network I/O and isolation of health/resolve caches."""

    def _no_socket(*args, **kwargs):
        raise AssertionError(f"Real network socket forbidden in offline D07 test: {args!r}")

    def _no_http(self, request, *args, **kwargs):
        raise AssertionError(f"Real HTTP send forbidden in offline D07 test: {getattr(request, 'url', request)!r}")

    monkeypatch.setattr(socket, "create_connection", _no_socket)
    monkeypatch.setattr(requests.Session, "send", _no_http)
    monkeypatch.setattr(cinema_providers, "_health_file_path", lambda: tmp_path / "cinema_health.json")
    monkeypatch.setattr(cinema_providers, "_cache_file_path", lambda: tmp_path / "cinema_resolve_cache.json")
    reset_source_health()
    cinema_providers._RESOLVE_CACHE.clear()
    close_cinema_http_pools()
    PSS.close_public_sessions()
    yield
    reset_source_health()
    cinema_providers._RESOLVE_CACHE.clear()
    close_cinema_http_pools()
    PSS.close_public_sessions()


# ==============================================================================
# 1. HTTPAdapter Pool=96 Expansion (cinema_providers & public_source_session)
# ==============================================================================


def test_d07_cinema_providers_http_adapter_pool_96_zero_evictions() -> None:
    assert CINEMA_POOL_CONNECTIONS == 96
    assert CINEMA_POOL_MAXSIZE == 96

    direct_sess = cinema_providers._get_pooled_session(None)
    proxied_sess = cinema_providers._get_pooled_session("http://127.0.0.1:7890")
    assert direct_sess is not proxied_sess

    for sess in (direct_sess, proxied_sess):
        http_adapter = sess.get_adapter("http://vod.example.test/api")
        https_adapter = sess.get_adapter("https://vod.example.test/api")
        assert http_adapter is not https_adapter
        for adapter in (http_adapter, https_adapter):
            assert adapter._pool_connections == 96
            assert adapter._pool_maxsize == 96
            assert adapter.poolmanager.pools._maxsize == 96

    # Verify all 54 built-in hosts fit concurrently inside the HTTPS PoolManager with 0 LRU evictions
    https_pm = direct_sess.get_adapter("https://vod.example.test/").poolmanager
    for idx in range(54):
        https_pm.connection_from_host(f"vod-node-{idx}.example.test", port=443, scheme="https")
    assert len(https_pm.pools) == 54


def test_d07_public_source_session_http_adapter_pool_96_and_stats() -> None:
    assert PSS.PUBLIC_POOL_CONNECTIONS == 96
    assert PSS.PUBLIC_POOL_MAXSIZE == 96

    direct_sess = PSS.get_public_http_session("https://mirror-a.example.test/api/vod")
    proxied_sess = PSS.get_public_http_session(
        "https://mirror-a.example.test/api/vod",
        proxy="http://127.0.0.1:7890",
    )
    assert direct_sess is not proxied_sess
    assert direct_sess.trust_env is False
    assert direct_sess.verify is True

    for sess in (direct_sess, proxied_sess):
        for prefix in ("http://", "https://"):
            adapter = sess.get_adapter(prefix)
            assert adapter._pool_connections == 96
            assert adapter._pool_maxsize == 96
            assert adapter.poolmanager.pools._maxsize == 96

    stats = PSS.public_session_pool_stats()
    assert stats["pool_connections"] == 96
    assert stats["pool_maxsize"] == 96
    assert stats["active_host_pools"] == 2


# ==============================================================================
# 2. match_playable_routes fast_mode=True, timeout=2.2, EWMA Priority & Backfill
# ==============================================================================


def test_d07_match_playable_routes_signature_and_fast_mode_early_return_on_stragglers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sig = inspect.signature(match_playable_routes)
    assert "fast_mode" in sig.parameters
    assert sig.parameters["fast_mode"].default is False
    assert "timeout" in sig.parameters
    assert sig.parameters["timeout"].default == 4.0

    # 10 sources: 6 Wave-1 fast (<1000ms EWMA) + 4 Wave-2 slow (>1500ms EWMA)
    sources = [
        CinemaSource(f"w1_{i}", f"快源{i}", "maccms_json", f"https://w1-{i}.example.org/api")
        for i in range(6)
    ] + [
        CinemaSource(f"w2_{i}", f"慢源{i}", "maccms_json", f"https://w2-{i}.example.org/api")
        for i in range(4)
    ]
    # Deliberately assign non-sequential EWMA latencies to verify lowest-EWMA ordering
    ewma_map = {
        "w1_0": 310,
        "w1_1": 120,
        "w1_2": 210,
        "w1_3": 410,
        "w1_4": 520,
        "w1_5": 610,
        "w2_0": 1500,
        "w2_1": 1650,
        "w2_2": 1800,
        "w2_3": 1950,
    }
    for sid, ms in ewma_map.items():
        record_source_health(sid, ok=True, latency_ms=ms)

    release_stragglers = threading.Event()
    straggler_cancelled = threading.Event()

    def _mock_single_fast_hit(src: CinemaSource, *, keyword: str = "", stop=None, **_kw):
        if src.id == "w1_1":
            time.sleep(0.015)
            ep = PlayEpisode("第01集", "https://cdn.w1-1.example.org/dune/1.m3u8", 0)
            rt = PlayRoute("快源1 · m3u8", src.id, src.name, (ep,), quality="1080P")
            return [CinemaItem("沙丘2|2024", "沙丘2", src.id, src.name, year="2024", routes=(rt,))], []
        # All other sources stall up to 3.5s unless interrupted by early-exit stop
        for _ in range(70):
            if stop is not None and (stop() if callable(stop) else stop.is_set()):
                straggler_cancelled.set()
                return [], []
            if release_stragglers.wait(timeout=0.05):
                break
        return [], []

    monkeypatch.setattr(cinema_providers, "fetch_cinema_catalog", _mock_single_fast_hit)

    try:
        # Scenario A: 1 fast healthy route + 9 slow stragglers -> returns in ~0.2s (far below timeout=2.2)
        t0 = time.perf_counter()
        routes_one = match_playable_routes(sources, "沙丘2", year="2024", fast_mode=True, timeout=2.2)
        elapsed_one = time.perf_counter() - t0
        assert len(routes_one) == 1
        assert routes_one[0].source_id == "w1_1"
        assert routes_one[0].latency_ms == 120
        assert elapsed_one < 0.55, f"Single fast hit took {elapsed_one:.3f}s (expected < 0.55s)"
        assert straggler_cancelled.wait(timeout=0.5)

        # Scenario B: 3 fast healthy routes arrive -> exits immediately (< 0.35s) ordered by lowest EWMA
        cinema_providers._RESOLVE_CACHE.clear()
        straggler_cancelled.clear()

        def _mock_three_fast_hits(src: CinemaSource, *, keyword: str = "", stop=None, **_kw):
            if src.id in ("w1_0", "w1_1", "w1_2"):
                time.sleep(0.01)
                ep = PlayEpisode("第01集", f"https://cdn.{src.id}.example.org/wandering/1.m3u8", 0)
                rt = PlayRoute(f"{src.name} · m3u8", src.id, src.name, (ep,), quality="1080P")
                return [CinemaItem("流浪地球2|2023", "流浪地球2", src.id, src.name, year="2023", routes=(rt,))], []
            for _ in range(70):
                if stop is not None and (stop() if callable(stop) else stop.is_set()):
                    straggler_cancelled.set()
                    return [], []
                if release_stragglers.wait(timeout=0.05):
                    break
            return [], []

        monkeypatch.setattr(cinema_providers, "fetch_cinema_catalog", _mock_three_fast_hits)
        t1 = time.perf_counter()
        routes_three = match_playable_routes(sources, "流浪地球2", year="2023", fast_mode=True, timeout=2.2)
        elapsed_three = time.perf_counter() - t1
        assert elapsed_three < 0.40, f"3 fast hits took {elapsed_three:.3f}s (expected < 0.40s)"
        assert [r.source_id for r in routes_three] == ["w1_1", "w1_2", "w1_0"]
        assert [r.latency_ms for r in routes_three] == [120, 210, 310]
    finally:
        release_stragglers.set()


def test_d07_match_playable_routes_fast_mode_respects_total_wall_budget_on_cascade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Wave-1 sources all stall; Wave-2 backup responds quickly -> cascades within overall timeout budget!
    sources = [
        CinemaSource(f"w1_{i}", f"一波{i}", "maccms_json", f"https://w1-{i}.example.org/api")
        for i in range(6)
    ] + [
        CinemaSource("w2_fast_backup", "二波救场", "maccms_json", "https://w2-bk.example.org/api"),
    ]
    for i in range(6):
        record_source_health(f"w1_{i}", ok=True, latency_ms=150 + i * 20)
    record_source_health("w2_fast_backup", ok=True, latency_ms=1400)

    release_all = threading.Event()

    def _mock_cascade(src: CinemaSource, *, keyword: str = "", stop=None, **_kw):
        if src.id == "w2_fast_backup":
            time.sleep(0.015)
            ep = PlayEpisode("第01集", "https://cdn.backup.example.org/ep1.m3u8", 0)
            rt = PlayRoute("二波救场 · m3u8", src.id, src.name, (ep,), quality="1080P")
            return [CinemaItem("长安三万里|2023", "长安三万里", src.id, src.name, year="2023", routes=(rt,))], []
        for _ in range(80):
            if stop is not None and (stop() if callable(stop) else stop.is_set()):
                return [], []
            if release_all.wait(timeout=0.05):
                break
        return [], []

    monkeypatch.setattr(cinema_providers, "fetch_cinema_catalog", _mock_cascade)

    try:
        t0 = time.perf_counter()
        routes = match_playable_routes(sources, "长安三万里", year="2023", fast_mode=True, timeout=0.9)
        elapsed = time.perf_counter() - t0
        assert len(routes) == 1
        assert routes[0].source_id == "w2_fast_backup"
        # Must stay strictly bounded by total timeout=0.9s (never 2x timeout for Wave-1 + Wave-2!)
        assert elapsed < 1.15, f"Wave-1->Wave-2 cascade exceeded wall budget: {elapsed:.3f}s"
    finally:
        release_all.set()


def test_d07_fast_mode_cache_does_not_block_async_full_backfill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sources = [
        CinemaSource(f"s_{i}", f"源{i}", "maccms_json", f"https://s{i}.example.org/api")
        for i in range(8)
    ]
    for i in range(6):
        record_source_health(f"s_{i}", ok=True, latency_ms=100 + i * 25)
    for i in range(6, 8):
        record_source_health(f"s_{i}", ok=True, latency_ms=1300 + i * 50)

    fetch_log: list[str] = []
    fetch_lock = threading.Lock()

    def _mock_all_hit(src: CinemaSource, *, keyword: str = "", **_kw):
        with fetch_lock:
            fetch_log.append(src.id)
        # Stagger Wave-1 tail and Wave-2 slightly so fast_mode returns <=3 fast routes first
        if src.id in ("s_0", "s_1", "s_2"):
            time.sleep(0.005)
        else:
            time.sleep(0.06)
        ep = PlayEpisode("第01集", f"https://cdn.{src.id}.example.org/qyn/1.m3u8", 0)
        rt = PlayRoute(f"{src.name} · m3u8", src.id, src.name, (ep,), quality="1080P")
        return [CinemaItem("庆余年|2024", "庆余年", src.id, src.name, year="2024", routes=(rt,))], []

    monkeypatch.setattr(cinema_providers, "fetch_cinema_catalog", _mock_all_hit)

    # 1) Immediate fast_mode=True returns fast subset (<= 3 routes) for instant playback
    fast_routes = match_playable_routes(sources, "庆余年", year="2024", fast_mode=True, timeout=2.2)
    assert 1 <= len(fast_routes) <= 3
    assert fast_routes[0].source_id == "s_0"

    # 2) Async background backfill (fast_mode=False) MUST NOT return truncated fast cache!
    full_routes = match_playable_routes(sources, "庆余年", year="2024", fast_mode=False, timeout=4.0)
    assert len(full_routes) >= 6
    assert len(full_routes) > len(fast_routes)
    assert full_routes[0].source_id == "s_0"

    # 3) Subsequent fast_mode=True reuses cached full backfill result with 0 extra fetches
    count_before = len(fetch_log)
    cached_fast = match_playable_routes(sources, "庆余年", year="2024", fast_mode=True, timeout=2.2)
    assert cached_fast == full_routes
    assert len(fetch_log) == count_before


# ==============================================================================
# 3. MacCMS Source Hygiene, Dead Stream Filtering & Health Demotion
# ==============================================================================


def test_d07_builtin_source_counts_preserved_and_hygiene_demotes_dead_sources() -> None:
    sources = default_cinema_sources()
    assert len(sources) == 54
    assert sum(1 for s in sources if s.enabled) == 52

    by_id = {s.id: s for s in sources}
    assert by_id["vod_jszy"].enabled is False
    assert by_id["archive_public_cinema"].enabled is False
    for demoted_id in ("vod_maoyan", "vod_wujin", "vod_shandian", "vod_okzy", "vod_ruyi"):
        assert demoted_id in DEMOTED_MACCMS_SOURCE_IDS
        assert is_source_hygiene_demoted(demoted_id) is True
        assert demoted_id in by_id
        assert by_id[demoted_id].enabled is True  # Catalog count contract intact!
        assert effective_source_latency_ms(demoted_id) >= 4000

    assert is_source_hygiene_demoted("vod_guangsu") is False
    assert is_source_hygiene_demoted("vod_dytt") is False

    # Cold-start Wave-1 Top-6 must exclude all hygiene-demoted sources AND avoid shared-CDN twins
    resolvers = resolver_sources_from(sources, for_search=True)
    wave1, wave2 = partition_search_waves(resolvers, wave1_size=6)
    wave1_ids = [s.id for s in wave1]
    wave2_ids = [s.id for s in wave2]

    assert len(wave1_ids) == 6
    assert not (set(wave1_ids) & set(DEMOTED_MACCMS_SOURCE_IDS))
    for demoted_id in DEMOTED_MACCMS_SOURCE_IDS:
        assert demoted_id in wave2_ids

    # At most one representative per SHARED_CDN_GROUPS in Wave-1
    wave1_groups = [SHARED_CDN_GROUPS[sid] for sid in wave1_ids if sid in SHARED_CDN_GROUPS]
    assert len(wave1_groups) == len(set(wave1_groups))

    # All hygiene-demoted untested sources rank strictly behind healthy untested peers
    ranked_ids = [s.id for s in rank_sources_by_health(resolvers)]
    assert ranked_ids.index("vod_guangsu") < ranked_ids.index("vod_maoyan")
    assert ranked_ids.index("vod_dytt") < ranked_ids.index("vod_wujin")
    assert ranked_ids.index("vod_ikun") < ranked_ids.index("vod_ruyi")

    # Self-healing: if a hygiene-demoted source succeeds locally with low latency, it re-enters Wave-1
    record_source_health("vod_maoyan", ok=True, latency_ms=115)
    assert effective_source_latency_ms("vod_maoyan") == 115
    w1_healed, _w2_healed = partition_search_waves(resolvers, wave1_size=6)
    assert "vod_maoyan" in [s.id for s in w1_healed]


def test_d07_dead_stream_host_filter_in_maccms_parser_and_route_matcher(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for bad_host in DEAD_STREAM_HOST_SUFFIXES:
        assert is_dead_stream_url(f"https://{bad_host}/2026/ep1.m3u8") is True
        assert is_dead_stream_url(f"https://cdn.sub.{bad_host}/2026/ep1.m3u8") is True
        # Boundary guard: unrelated lookalike suffix must NOT false-positive
        assert is_dead_stream_url(f"https://safe-{bad_host}/2026/ep1.m3u8") is False
    assert is_dead_stream_url("https://v.healthy-cdn.example.org/index.m3u8") is False

    src = CinemaSource("vod_mix", "混合测试源", "maccms_json", "https://mix.example.org/api")
    item = _maccms_item_from_dict(
        {
            "vod_id": "777",
            "vod_name": "黑神话测试剧",
            "type_name": "国产剧",
            "vod_year": "2026",
            "vod_play_from": "deadm3u8$$$goodm3u8",
            "vod_play_url": (
                "第01集$https://play.maoyanplay.top/bad/1.m3u8#第02集$https://v.ppqrrs.com/bad/2.m3u8"
                "$$$第01集$https://cdn.healthy.example.org/good/1.m3u8"
            ),
        },
        src,
    )
    assert item is not None and item.playable is True
    assert len(item.routes) == 1
    assert [ep.url for ep in item.routes[0].episodes] == ["https://cdn.healthy.example.org/good/1.m3u8"]

    # Route matcher defense-in-depth skips routes pointing to dead stream hosts even from custom adapters
    dead_rt = PlayRoute("死链", src.id, src.name, (PlayEpisode("第01集", "https://v.ryiplay18.com/1.m3u8", 0),))
    good_rt = PlayRoute("好链", src.id, src.name, (PlayEpisode("第01集", "https://cdn.ok.example.org/1.m3u8", 0),))
    monkeypatch.setattr(
        cinema_providers,
        "fetch_cinema_catalog",
        lambda s, **_kw: (
            [CinemaItem("死链过滤|2026", "死链过滤", s.id, s.name, year="2026", routes=(dead_rt, good_rt))],
            [],
        ),
    )
    matched = match_playable_routes([src], "死链过滤", year="2026", fast_mode=True, timeout=2.2)
    assert len(matched) == 1
    assert matched[0].episodes[0].url == "https://cdn.ok.example.org/1.m3u8"


def test_d07_malformed_upstream_demotes_source_out_of_wave1_and_cached_latencies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad_src = CinemaSource("vod_poison", "异常源", "maccms_json", "https://poison.example.org/api")
    healthy = [
        CinemaSource(f"vod_ok_{i}", f"稳定源{i}", "maccms_json", f"https://ok{i}.example.org/api")
        for i in range(6)
    ]
    record_source_health(bad_src.id, ok=True, latency_ms=90)
    for idx, s in enumerate(healthy):
        record_source_health(s.id, ok=True, latency_ms=200 + idx * 50)

    class _HtmlResp:
        status_code = 200
        headers = {"Content-Type": "text/html; charset=utf-8"}
        encoding = "utf-8"

        def __init__(self, text: str) -> None:
            self._buf = io.BytesIO(text.encode("utf-8"))

        def iter_content(self, chunk_size: int = 32768):
            while True:
                ch = self._buf.read(chunk_size)
                if not ch:
                    break
                yield ch

        def close(self) -> None:
            return None

    class _PoisonSess:
        def get(self, _url: str, **_kw):
            return _HtmlResp("<!DOCTYPE html><html><body>Access Denied</body></html>")

    monkeypatch.setattr(cinema_providers, "_make_session", lambda _s, proxy=None: (_PoisonSess(), {}, False))
    with pytest.raises(MalformedUpstreamError):
        fetch_cinema_catalog(bad_src, keyword="三体", page=1)

    st = get_source_health(bad_src.id)
    assert st["malformed_fail"] >= 1.0
    assert st["cooldown_until"] > time.monotonic()

    w1, w2 = partition_search_waves([bad_src, *healthy], wave1_size=6)
    assert bad_src.id not in [s.id for s in w1]
    assert bad_src.id in [s.id for s in w2]

    _save_disk_source_health(force=True)
    disk_data = json.loads((tmp_path / "cinema_health.json").read_text(encoding="utf-8"))
    assert is_health_entry_demoted(disk_data[bad_src.id]) is True
    cached = load_cached_source_latencies(tmp_path)
    assert bad_src.id not in cached
    assert healthy[0].id in cached
