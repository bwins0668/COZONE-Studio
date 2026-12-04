"""Offline unit tests for COZONE v1.0.0 Cinema VOD source pool, compliance guards & fast failover."""
from __future__ import annotations

import io
import json
import re
import socket
from urllib.parse import urlsplit

import pytest
import requests

from cozone.core.cinema_models import CinemaItem, CinemaSource, PlayEpisode, PlayRoute
import cozone.core.cinema_providers as cinema_providers
from cozone.core.cinema_providers import (
    MacCmsSiteAdapter,
    _maccms_item_from_dict,
    builtin_vod_sources,
    is_search_supported,
    match_playable_routes,
    parse_m3u_playlist,
    rank_sources_by_health,
    record_source_health,
    reset_source_health,
    resolver_sources_from,
    search_cinema_sources,
    verify_stream_url,
)
from cozone.core.cinema_sources import (
    CINEMA_STORE_SCHEMA,
    FORBIDDEN_CINEMA_DOMAIN_TOKENS,
    CinemaSourceStore,
    default_cinema_sources,
    parse_imported_vod_json,
    validate_cinema_endpoint,
)


@pytest.fixture(autouse=True)
def _zero_public_network_guard(monkeypatch):
    """Hard guarantee: zero real outbound socket or HTTP traffic during unit tests."""

    def _blocked_connect(*args, **kwargs):
        raise AssertionError(f"Unexpected network socket connection in offline test: {args!r}")

    def _blocked_send(self, request, *args, **kwargs):
        raise AssertionError(f"Unexpected HTTP request in offline test: {getattr(request, 'url', request)!r}")

    monkeypatch.setattr(socket, "create_connection", _blocked_connect)
    monkeypatch.setattr(requests.Session, "send", _blocked_send)
    reset_source_health()
    cinema_providers._RESOLVE_CACHE.clear()
    yield
    reset_source_health()
    cinema_providers._RESOLVE_CACHE.clear()


def test_v100_builtin_cinema_sources_count_uniqueness_and_https_validity():
    sources = default_cinema_sources()
    enabled_sources = [s for s in sources if s.enabled]
    enabled_vods = builtin_vod_sources(enabled_only=True)

    # At least 26 verified healthy built-in sources (both overall enabled and pure MacCMS VODs)
    assert len(sources) >= 26
    assert len(enabled_sources) >= 26
    assert len(enabled_vods) >= 26

    # Primary catalog discovery order locked
    assert sources[0].id == "rrdynb_catalog"
    assert sources[0].enabled is True
    assert sources[1].id == "hot_aggregator"
    assert sources[1].enabled is True

    # Unique valid IDs and unique public HTTPS endpoints across all built-ins
    id_re = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
    seen_ids: set[str] = set()
    seen_endpoints: set[str] = set()
    for src in sources:
        assert id_re.match(src.id), f"Invalid source ID: {src.id}"
        assert src.id not in seen_ids, f"Duplicate source ID: {src.id}"
        seen_ids.add(src.id)
        assert src.is_builtin is True

        ok, why = validate_cinema_endpoint(src.endpoint)
        assert ok is True, f"Invalid endpoint for {src.id} ({src.endpoint}): {why}"
        sp = urlsplit(src.endpoint)
        assert sp.scheme == "https", f"Built-in source {src.id} must use HTTPS: {src.endpoint}"
        norm_ep = src.endpoint.rstrip("/").lower()
        assert norm_ep not in seen_endpoints, f"Duplicate built-in endpoint on {src.id}: {src.endpoint}"
        seen_endpoints.add(norm_ep)

    # Dead legacy CDNs removed or demoted to disabled backup
    by_id = {s.id: s for s in sources}
    for purged_id in ("vod_bfzy", "vod_lzi", "vod_tyys"):
        assert purged_id not in by_id
    assert "vod_jszy" in by_id
    assert by_id["vod_jszy"].enabled is False


def test_v100_zero_forbidden_or_adult_domains_and_ssrf_validation():
    sources = default_cinema_sources()
    forbidden_checks = (
        *FORBIDDEN_CINEMA_DOMAIN_TOKENS,
        "ckzy",
        "91porn",
        "xvideos",
        "pornhub",
    )
    for src in sources:
        blob = f"{src.id} {src.name} {src.endpoint} {src.note}".lower()
        for bad in forbidden_checks:
            assert bad not in blob, f"Forbidden token {bad!r} found in built-in source {src.id}"

    # Forbidden domains & SSRF targets rejected by validate_cinema_endpoint & JSON importer
    bad_urls = [
        "https://www.instagram.com/reel/xyz/",
        "https://api.cg51.com/api.php/provide/vod/",
        "https://vod.51cg1.com/api.php/provide/vod/",
        "https://api.lclf.org/api.php/provide/vod/",
        "https://vod.cgw99.com/api.php/provide/vod/",
        "https://api.hjsq.cc/api.php/provide/vod/",
        "https://haijiao.com/api.php/provide/vod/",
        "https://vod.qysq.net/api.php/provide/vod/",
        "http://127.0.0.1:8080/api.php/provide/vod/",
        "http://localhost/api.php/provide/vod/",
        "http://10.0.0.8/api.php/provide/vod/",
        "http://172.16.5.4/api.php/provide/vod/",
        "http://192.168.1.20/api.php/provide/vod/",
        "http://169.254.169.254/latest/meta-data/",
        "https://admin:secret@vod.example.com/api.php/provide/vod/",
        "file:///etc/passwd",
        "ftp://vod.example.com/list.m3u",
    ]
    for bad_u in bad_urls:
        ok, why = validate_cinema_endpoint(bad_u)
        assert ok is False and why, f"Expected {bad_u} to be rejected"
        assert verify_stream_url(bad_u) is False

    pack = json.dumps(
        {
            "api_site": {
                "good_vod": {"name": "合规测试源", "api": "https://clean-vod.example.org/api.php/provide/vod/"},
                "bad_ig": {"name": "违规IG", "api": "https://instagram.com/api/vod/"},
                "bad_cg": {"name": "违规吃瓜", "api": "https://cg51.example.org/api.php/provide/vod/"},
                "bad_hj": {"name": "违规海角", "api": "https://hjsq.example.org/api.php/provide/vod/"},
            }
        }
    )
    imported, errs = parse_imported_vod_json(pack)
    assert [s.id for s in imported] == ["good_vod"]
    assert len(errs) == 3


def test_v100_maccms_and_m3u_strip_adult_categories_and_unsafe_streams():
    src = CinemaSource("vod_clean", "测试源", "maccms_json", "https://clean.example.org/api.php/provide/vod/")

    for adult_cat in ("伦理片", "里番动漫", "港台三级", "写真热舞", "福利专区", "成人影视"):
        blocked = _maccms_item_from_dict(
            {
                "vod_id": "99",
                "vod_name": "测试条目",
                "type_name": adult_cat,
                "vod_play_from": "m3u8",
                "vod_play_url": "第01集$https://cdn.example.org/99/index.m3u8",
            },
            src,
        )
        assert blocked is None, f"Adult category {adult_cat!r} should be filtered out"

    # Mixed route: unsafe loopback / forbidden stream episodes stripped while public HLS survives
    mixed = _maccms_item_from_dict(
        {
            "vod_id": "101",
            "vod_name": "长安的荔枝",
            "type_name": "国产剧",
            "vod_year": "2026",
            "vod_pic": "http://127.0.0.1:9000/leak.jpg",
            "vod_play_from": "badroute$$$cleanm3u8",
            "vod_play_url": (
                "第01集$http://127.0.0.1:8080/ssrf.m3u8#第02集$https://cg51.example.org/bad.m3u8"
                "$$$第01集$https://cdn.example.org/ep1/index.m3u8"
            ),
        },
        src,
    )
    assert mixed is not None and mixed.playable is True
    assert mixed.poster_url == ""
    assert len(mixed.routes) == 1
    assert [ep.url for ep in mixed.routes[0].episodes] == ["https://cdn.example.org/ep1/index.m3u8"]

    # M3U parser also filters adult groups and SSRF stream links
    m3u_text = (
        "#EXTM3U\n"
        '#EXTINF:-1 group-title="伦理片",成人测试\n'
        "https://cdn.example.org/adult.m3u8\n"
        '#EXTINF:-1 group-title="纪录片",内网流\n'
        "http://192.168.1.1/internal.m3u8\n"
        '#EXTINF:-1 group-title="纪录片",地球脉动\n'
        "https://cdn.example.org/planet.m3u8\n"
    )
    m3u_items, m3u_cats = parse_m3u_playlist(m3u_text, src)
    assert [it.title for it in m3u_items] == ["地球脉动"]
    assert [c.name for c in m3u_cats] == ["纪录片"]


def test_v100_store_schema_v8_migration_purges_dead_and_demotes_jszy(tmp_path):
    store = CinemaSourceStore(tmp_path)
    assert CINEMA_STORE_SCHEMA == 8
    store.path.write_text(
        json.dumps(
            {
                "schema": 7,
                "sources": [
                    {
                        "id": "vod_jszy",
                        "name": "极速线路",
                        "kind": "maccms_json",
                        "endpoint": "https://jszyapi.com/api.php/provide/vod/",
                        "enabled": True,
                        "is_builtin": True,
                    },
                    {
                        "id": "vod_bfzy",
                        "name": "暴风线路",
                        "kind": "maccms_json",
                        "endpoint": "https://bfzyapi.com/api.php/provide/vod/",
                        "enabled": True,
                        "is_builtin": True,
                    },
                    {
                        "id": "vod_dytt",
                        "name": "电影天堂",
                        "kind": "maccms_json",
                        "endpoint": "https://caiji.dyttzyapi.com/api.php/provide/vod/",
                        "enabled": False,
                        "is_builtin": True,
                    },
                    {
                        "id": "user_ok",
                        "name": "用户自建源",
                        "kind": "maccms_json",
                        "endpoint": "https://my-vod.example.net/api.php/provide/vod/",
                        "enabled": True,
                        "is_builtin": False,
                    },
                    {
                        "id": "user_bad",
                        "name": "违规自定义",
                        "kind": "maccms_json",
                        "endpoint": "https://hjsq.example.net/api.php/provide/vod/",
                        "enabled": True,
                        "is_builtin": False,
                    },
                ],
                "subscriptions": ["https://subs.example.net/pack.json"],
            }
        ),
        encoding="utf-8",
    )

    loaded = store.load()
    by_id = {s.id: s for s in loaded}
    assert loaded[0].id == "rrdynb_catalog"
    assert "vod_bfzy" not in by_id
    assert by_id["vod_jszy"].enabled is False  # Demoted despite v7 enabled=True
    assert by_id["vod_dytt"].enabled is False  # User toggle preserved on surviving healthy built-in
    assert by_id["vod_maoyan"].enabled is True  # New v1.0.0 verified built-in added
    assert "user_ok" in by_id
    assert "user_bad" not in by_id
    assert store.load_subscriptions() == ["https://subs.example.net/pack.json"]


def test_v100_fast_failover_health_ranking_and_search_disabled_isolation(tmp_path, monkeypatch):
    monkeypatch.setattr(cinema_providers, "_health_file_path", lambda: tmp_path / "cinema_health.json")
    monkeypatch.setattr(cinema_providers, "_cache_file_path", lambda: tmp_path / "cinema_resolve_cache.json")
    reset_source_health()

    s1 = CinemaSource("s1", "节点1", "maccms_json", "https://s1.example.org/api")
    s2 = CinemaSource("s2", "节点2", "maccms_json", "https://s2.example.org/api")
    s3 = CinemaSource("s3", "节点3", "maccms_json", "https://s3.example.org/api")
    s4 = CinemaSource("s4", "节点4", "maccms_json", "https://s4.example.org/api")

    # Single cold-start failure on s1 immediately demotes s1 behind untested healthy built-ins s2 & s3!
    record_source_health("s1", ok=False, latency_ms=4000)
    record_source_health("s4", ok=True, latency_ms=190)
    for _ in range(3):
        record_source_health("s3", ok=False, latency_ms=5000)

    ranked_ids = [s.id for s in rank_sources_by_health([s1, s2, s3, s4])]
    assert ranked_ids == ["s4", "s2", "s1", "s3"]

    # Search-disabled response ("暂不支持搜索") marks search unsupported WITHOUT poisoning browse health
    reset_source_health()
    s_nosrch = CinemaSource("vod_nosrch", "仅目录源", "maccms_json", "https://nosrch.example.org/api")
    record_source_health("vod_nosrch", ok=True, latency_ms=260)

    class _FakeResp:
        status_code = 200
        headers = {"Content-Type": "text/html; charset=utf-8"}
        encoding = "utf-8"

        def __init__(self, payload: bytes):
            self._buf = io.BytesIO(payload)

        def iter_content(self, chunk_size: int = 32768):
            while True:
                ch = self._buf.read(chunk_size)
                if not ch:
                    break
                yield ch

        def close(self):
            pass

    class _FakeSess:
        def get(self, url, **_kw):
            return _FakeResp("暂不支持搜索".encode("utf-8"))

    monkeypatch.setattr(cinema_providers, "_make_session", lambda src, proxy=None: (_FakeSess(), {}, False))
    items, _cats = MacCmsSiteAdapter(s_nosrch).fetch_catalog(keyword="凡人修仙传")
    assert items == []
    assert is_search_supported("vod_nosrch") is False
    # Browse health must remain untainted (fail_cnt == 0)
    assert cinema_providers.get_source_health("vod_nosrch")["fail_cnt"] == 0.0
    # Excluded from search resolvers, kept in browse resolvers
    assert [s.id for s in resolver_sources_from([s_nosrch, s2], for_search=True)] == ["s2"]
    assert "vod_nosrch" in [s.id for s in resolver_sources_from([s_nosrch, s2], for_search=False)]


def test_v100_match_playable_routes_fast_mode_cascades_to_backup_slice(tmp_path, monkeypatch):
    monkeypatch.setattr(cinema_providers, "_health_file_path", lambda: tmp_path / "cinema_health.json")
    monkeypatch.setattr(cinema_providers, "_cache_file_path", lambda: tmp_path / "cinema_resolve_cache.json")
    reset_source_health()

    resolvers = [
        CinemaSource(f"r{i}", f"源{i}", "maccms_json", f"https://r{i}.example.org/api.php/provide/vod/")
        for i in range(1, 7)
    ]
    good_route = (
        PlayRoute(
            "源6 · m3u8",
            "r6",
            "源6",
            (PlayEpisode("第01集", "https://cdn6.example.org/ep1.m3u8", 0),),
            quality="1080P",
        ),
    )

    queried: list[str] = []

    def _fake_catalog(src, *, keyword="", **_kw):
        queried.append(src.id)
        if src.id in {"r1", "r2", "r3", "r4"}:
            raise RuntimeError("upstream timeout")
        if src.id == "r6":
            return [
                CinemaItem(
                    key="凡人修仙传|2025",
                    title="凡人修仙传",
                    source_id="r6",
                    source_name="源6",
                    year="2025",
                    routes=good_route,
                )
            ], []
        return [], []

    monkeypatch.setattr(cinema_providers, "fetch_cinema_catalog", _fake_catalog)

    routes = match_playable_routes(resolvers, "凡人修仙传 (2025)", year="2025", fast_mode=True)
    assert len(routes) == 1
    assert routes[0].source_id == "r6"
    assert "r6" in queried

    # Search across sources also skips disabled/failing and merges playable routes cleanly
    s_items, statuses, _filt = search_cinema_sources(resolvers, "凡人修仙传")
    assert len(s_items) == 1
    assert s_items[0].routes[0].episodes[0].url == "https://cdn6.example.org/ep1.m3u8"
    assert "命中 1 条" in statuses["r6"]
