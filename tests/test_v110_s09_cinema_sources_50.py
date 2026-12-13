"""Offline verification suite for COZONE Studio v1.1.0 S09:
- Online Cinema built-in source expansion (32 -> 50+ unique-host HTTPS VODs, preserving all 32 legacy IDs & order)
- XXE-hardened MacCMS v10 XML (`maccms_xml`) catalog & detail m3u8 adapter with 1:1 `maccms_json` model parity
- Seamless `CinemaSourceStore` migration merging new built-in sources without clobbering user disabled/custom entries
- Two-wave (<0.9s, Wave-1 <0.3s early `on_partial`) EWMA-tiered streaming search, soft `source_health_router` bridge,
  pooled `requests.Session` reuse, and lowest-latency-first multi-route merging.
"""
from __future__ import annotations

import io
import json
from pathlib import Path
import socket
import sys
import threading
import time
from types import ModuleType
from urllib.parse import urlsplit

import pytest
import requests

import cozone.core.cinema_curated as cinema_curated
from cozone.core.cinema_models import (
    CinemaCategory,
    CinemaItem,
    CinemaSource,
    PlayEpisode,
    PlayRoute,
    make_item_key,
)
import cozone.core.cinema_providers as cinema_providers
from cozone.core.cinema_providers import (
    SITE_ADAPTER_REGISTRY,
    MacCmsXmlSiteAdapter,
    _maccms_item_from_dict,
    builtin_vod_sources,
    effective_source_latency_ms,
    fetch_cinema_catalog,
    fetch_cinema_detail,
    merge_and_rank_cinema_items,
    parse_maccms_xml,
    partition_search_waves,
    record_source_health,
    reset_source_health,
    resolver_sources_from,
    search_cinema_sources,
    sort_item_routes_by_latency,
)
from cozone.core.cinema_sources import (
    CINEMA_BUILTIN_CATALOG_REV,
    CINEMA_SOURCE_KINDS,
    CINEMA_STORE_SCHEMA,
    CinemaSourceStore,
    default_cinema_sources,
    parse_imported_vod_json,
    validate_cinema_endpoint,
)

LEGACY_32_IDS: tuple[str, ...] = (
    "rrdynb_catalog",
    "hot_aggregator",
    "vod_guangsu",
    "vod_dytt",
    "vod_maoyan",
    "vod_ikun",
    "vod_xinlang",
    "vod_zuid",
    "vod_jyzy",
    "vod_huohu",
    "vod_hongniu",
    "vod_uku",
    "vod_subo",
    "vod_ffzy",
    "vod_360",
    "vod_hongniu_bak",
    "vod_jinying_bak",
    "vod_modu",
    "vod_modu_bak",
    "vod_huya",
    "vod_iqiyi",
    "vod_ruyi",
    "vod_wujin",
    "vod_suoni",
    "vod_yinghua",
    "vod_kuaiche",
    "vod_shandian",
    "vod_niuniu",
    "vod_yaya",
    "vod_okzy",
    "vod_jszy",
    "archive_public_cinema",
)


@pytest.fixture(autouse=True)
def _strict_offline_barrier(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Guarantee zero real outbound network calls and isolate health/resolve disk state."""

    def _forbid_socket(*args, **kwargs):
        raise AssertionError(f"Forbidden real network socket in offline unit test: {args!r}")

    def _forbid_http(self, request, *args, **kwargs):
        raise AssertionError(f"Forbidden real HTTP send in offline unit test: {getattr(request, 'url', request)!r}")

    monkeypatch.setattr(socket, "create_connection", _forbid_socket)
    monkeypatch.setattr(requests.Session, "send", _forbid_http)
    monkeypatch.setattr(cinema_providers, "_health_file_path", lambda: tmp_path / "cinema_health.json")
    monkeypatch.setattr(cinema_providers, "_cache_file_path", lambda: tmp_path / "cinema_resolve_cache.json")
    reset_source_health()
    cinema_providers._RESOLVE_CACHE.clear()
    cinema_curated.reset_curated_runtime_state()
    yield
    reset_source_health()
    cinema_providers._RESOLVE_CACHE.clear()
    cinema_curated.reset_curated_runtime_state()


class _FakeHttpResponse:
    def __init__(self, body: str | bytes, *, status_code: int = 200, content_type: str = "application/xml; charset=utf-8"):
        raw = body.encode("utf-8") if isinstance(body, str) else bytes(body)
        self._buf = io.BytesIO(raw)
        self.status_code = status_code
        self.headers = {"Content-Type": content_type}
        self.encoding = "utf-8"

    def iter_content(self, chunk_size: int = 32768):
        while True:
            chunk = self._buf.read(chunk_size)
            if not chunk:
                break
            yield chunk

    def close(self) -> None:
        return None


# ==============================================================================
# 1. Built-in 50+ Sources Inventory, Legacy-32 Order Compatibility & Public URL Guard
# ==============================================================================


def test_s09_builtin_sources_50_plus_unique_public_https_and_legacy_32_preserved() -> None:
    sources = default_cinema_sources()
    enabled_sources = [s for s in sources if s.enabled]
    xml_sources = [s for s in sources if s.kind == "maccms_xml"]

    assert len(sources) >= 50, f"Expected >= 50 built-in cinema sources, got {len(sources)}"
    assert len(enabled_sources) >= 50, f"Expected >= 50 enabled built-in cinema sources, got {len(enabled_sources)}"
    assert len(builtin_vod_sources(enabled_only=True)) >= 48
    assert len(xml_sources) >= 3, "Expected built-in maccms_xml fast sources in default pool"

    # Exact preservation of all original 32 IDs & index ordering
    assert tuple(s.id for s in sources[:32]) == LEGACY_32_IDS
    assert "maccms_xml" in CINEMA_SOURCE_KINDS
    assert "maccms_xml" in SITE_ADAPTER_REGISTRY

    seen_ids: set[str] = set()
    seen_endpoints: set[str] = set()
    seen_hosts: set[str] = set()
    for src in sources:
        assert src.id not in seen_ids, f"Duplicate source ID: {src.id}"
        seen_ids.add(src.id)
        assert src.is_builtin is True
        assert src.kind in CINEMA_SOURCE_KINDS

        ok, why = validate_cinema_endpoint(src.endpoint, allow_private=False)
        assert ok is True, f"Source {src.id} failed public endpoint check ({src.endpoint}): {why}"

        sp = urlsplit(src.endpoint)
        assert sp.scheme == "https", f"Source {src.id} must use HTTPS: {src.endpoint}"
        host = (sp.hostname or "").lower()
        assert host and host not in seen_hosts, f"Duplicate upstream hostname {host!r} on {src.id}"
        seen_hosts.add(host)

        ep_norm = src.endpoint.rstrip("/").lower()
        assert ep_norm not in seen_endpoints, f"Duplicate endpoint {ep_norm!r} on {src.id}"
        seen_endpoints.add(ep_norm)

    # Resolver pool includes both maccms_json and maccms_xml sources
    resolvers = resolver_sources_from(sources)
    resolver_kinds = {s.kind for s in resolvers}
    assert "maccms_json" in resolver_kinds
    assert "maccms_xml" in resolver_kinds


# ==============================================================================
# 2. MacCMS v10 XML (`maccms_xml`) List/Detail Parsing Parity & XXE Hardening
# ==============================================================================


def test_s09_maccms_xml_list_and_detail_parity_adult_ssrf_filter_and_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    xml_src = CinemaSource(
        id="vod_lzi_xml",
        name="量子XML快线",
        kind="maccms_xml",
        endpoint="https://cj.lziapi.com/api.php/provide/vod/at/xml/",
        role="both",
    )
    json_src = CinemaSource(
        id="vod_lzi_xml",
        name="量子XML快线",
        kind="maccms_json",
        endpoint="https://cj.lziapi.com/api.php/provide/vod/at/xml/",
        role="both",
    )

    # 1) ac=list XML: parses <class><ty> categories (filtering adult categories) & catalog <video> summaries
    list_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="5.1">
      <list page="1" pagecount="120" pagesize="20" recordcount="2400">
        <video>
          <last>2026-12-13 20:00:00</last>
          <id>8801</id>
          <tid>13</tid>
          <name><![CDATA[凡人修仙传]]></name>
          <type>国产动漫</type>
          <dt>lzm3u8</dt>
          <note><![CDATA[更新至第128集]]></note>
        </video>
        <video>
          <id>8802</id>
          <tid>5</tid>
          <name><![CDATA[违规条目]]></name>
          <type>伦理片</type>
          <note><![CDATA[HD]]></note>
        </video>
      </list>
      <class>
        <ty id="1">电影</ty>
        <ty id="4">国产动漫</ty>
        <ty id="5">伦理片</ty>
        <ty id="56">里番动漫</ty>
      </class>
    </rss>"""
    list_items, list_cats = parse_maccms_xml(list_xml, xml_src)
    assert [c.id for c in list_cats] == ["all", "1", "4"]
    assert [c.name for c in list_cats] == ["全部最新", "电影", "国产动漫"]
    assert len(list_items) == 1
    assert list_items[0].vod_id == "8801"
    assert list_items[0].title == "凡人修仙传"
    assert list_items[0].playable is False

    # 2) ac=detail XML with <dl><dd flag="...">: exact CinemaItem & PlayRoute parity with maccms_json
    play_group_m3u8 = (
        "第01集$https://v.cdn-example.org/202612/ep01/index.m3u8"
        "#第02集$https://v.cdn-example.org/202612/ep02/index.m3u8"
        "#第03集$http://127.0.0.1:8080/ssrf.m3u8"
    )
    play_group_html = "第01集$https://v.cdn-example.org/share/html_player_not_direct"
    detail_xml = f"""<?xml version="1.0" encoding="utf-8"?>
    <rss version="5.1">
      <list page="1" pagecount="1" pagesize="20" recordcount="1">
        <video>
          <last>2026-12-13 21:00:00</last>
          <id>8801</id>
          <tid>4</tid>
          <name><![CDATA[凡人修仙传]]></name>
          <type>国产动漫</type>
          <pic>https://img.cdn-example.org/poster/8801.webp</pic>
          <area>中国大陆</area>
          <year>2025</year>
          <note><![CDATA[1080P 更新至第02集]]></note>
          <actor><![CDATA[钱文青,杨天翔]]></actor>
          <director><![CDATA[王裕仁]]></director>
          <dl>
            <dd flag="liangzi"><![CDATA[{play_group_html}]]></dd>
            <dd flag="lzm3u8"><![CDATA[{play_group_m3u8}]]></dd>
          </dl>
          <des><![CDATA[山村少年韩立刻苦修行历练成长。]]></des>
        </video>
      </list>
    </rss>"""
    xml_items, _ = parse_maccms_xml(detail_xml, xml_src)
    assert len(xml_items) == 1
    xml_item = xml_items[0]

    json_item = _maccms_item_from_dict(
        {
            "vod_id": "8801",
            "vod_name": "凡人修仙传",
            "type_name": "国产动漫",
            "vod_pic": "https://img.cdn-example.org/poster/8801.webp",
            "vod_area": "中国大陆",
            "vod_year": "2025",
            "vod_remarks": "1080P 更新至第02集",
            "vod_actor": "钱文青,杨天翔",
            "vod_director": "王裕仁",
            "vod_content": "山村少年韩立刻苦修行历练成长。",
            "vod_play_from": "liangzi$$$lzm3u8",
            "vod_play_url": f"{play_group_html}$$$" + play_group_m3u8,
        },
        json_src,
    )
    assert json_item is not None
    assert xml_item == json_item
    assert xml_item.playable is True
    assert len(xml_item.routes) == 1
    assert xml_item.routes[0].name == "量子XML快线 · lzm3u8"
    assert [ep.url for ep in xml_item.routes[0].episodes] == [
        "https://v.cdn-example.org/202612/ep01/index.m3u8",
        "https://v.cdn-example.org/202612/ep02/index.m3u8",
    ]

    # 3) MacCmsXmlSiteAdapter end-to-end: ac=detail -> ac=videolist fallback + fetch_detail hydration
    requested_urls: list[str] = []

    class _XmlSession:
        def get(self, url: str, **_kwargs):
            requested_urls.append(url)
            if "ac=list" in url:
                return _FakeHttpResponse(list_xml)
            if "ac=detail" in url and "ids=" not in url:
                # Simulate legacy XML endpoint returning summary rows on ac=detail, full <dl> on ac=videolist
                return _FakeHttpResponse(list_xml)
            return _FakeHttpResponse(detail_xml)

    monkeypatch.setattr(cinema_providers, "_make_session", lambda src, proxy=None: (_XmlSession(), {}, False))
    cat_items, cats = fetch_cinema_catalog(xml_src, page=1)
    assert len(cat_items) == 1 and cat_items[0].playable is True
    assert len(cats) == 3
    assert any("ac=videolist" in u for u in requested_urls)

    hydrated = fetch_cinema_detail(xml_src, list_items[0])
    assert hydrated.playable is True
    assert len(hydrated.routes[0].episodes) == 2

    # 4) JSON pack importer auto-detects / preserves maccms_xml endpoints
    imported, errs = parse_imported_vod_json(
        json.dumps(
            {
                "sites": [
                    {"key": "ext_xml", "name": "外部XML源", "api": "https://xml.example.org/api.php/provide/vod/at/xml/"},
                ]
            }
        )
    )
    assert errs == []
    assert len(imported) == 1 and imported[0].kind == "maccms_xml"


@pytest.mark.parametrize(
    ("label", "malicious_or_bad_xml"),
    [
        ("empty", "   "),
        ("html_gateway_error", "<html><body><h1>502 Bad Gateway</h1></body></html>"),
        ("truncated_xml", '<?xml version="1.0"?><rss><list><video><id>1</id>'),
        ("unexpected_root", '<?xml version="1.0"?><catalog><item>1</item></catalog>'),
        (
            "xxe_file_passwd",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
            "<rss><list><video><id>1</id><name>&xxe;</name></video></list></rss>",
        ),
        (
            "xxe_ssrf_http",
            '<?xml version="1.0"?>'
            '<!DOCTYPE rss [<!ENTITY xxe SYSTEM "http://127.0.0.1:9000/pwn">]>'
            "<rss><list><video><id>1</id><name>&xxe;</name></video></list></rss>",
        ),
        (
            "xxe_parameter_entity",
            '<?xml version="1.0"?>'
            '<!DOCTYPE rss [<!ENTITY % remote SYSTEM "http://169.254.169.254/latest/meta-data/">%remote;]>'
            "<rss><list></list></rss>",
        ),
        (
            "billion_laughs_entity_bomb",
            '<?xml version="1.0"?>'
            '<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;">]>'
            "<rss><list><video><id>1</id><name>&lol2;</name></video></list></rss>",
        ),
    ],
)
def test_s09_maccms_xml_rejects_malformed_and_xxe_payloads(label: str, malicious_or_bad_xml: str) -> None:
    src = CinemaSource("vod_xml_sec", "安全测试XML", "maccms_xml", "https://xml.example.org/api.php/provide/vod/at/xml/")
    with pytest.raises(ValueError):
        parse_maccms_xml(malicious_or_bad_xml, src)


# ==============================================================================
# 3. Seamless `CinemaSourceStore` Migration for Legacy User Configs
# ==============================================================================


def test_s09_source_store_migrates_legacy_configs_preserving_user_toggles_and_custom(tmp_path: Path) -> None:
    # Simulate a pre-v1.1.0 user config (schema 8 without builtin_rev, only 4 old built-ins + 1 custom source)
    legacy_dir = tmp_path / "legacy_v8"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    legacy_payload = {
        "schema": CINEMA_STORE_SCHEMA,
        "sources": [
            {
                "id": "rrdynb_catalog",
                "name": "人人电影网（精选片单）",
                "kind": "rrdynb_catalog",
                "endpoint": "https://www.rrdynb.com",
                "enabled": True,
                "is_builtin": True,
                "role": "catalog",
            },
            {
                "id": "vod_dytt",
                "name": "电影天堂",
                "kind": "maccms_json",
                "endpoint": "https://caiji.dyttzyapi.com/api.php/provide/vod/",
                "enabled": False,  # User manually disabled this built-in!
                "is_builtin": True,
                "role": "both",
            },
            {
                "id": "vod_guangsu",
                "name": "光速线路",
                "kind": "maccms_json",
                "endpoint": "https://api.guangsuapi.com/api.php/provide/vod/at/json",
                "enabled": True,
                "is_builtin": True,
                "role": "both",
            },
            {
                "id": "user_private_cdn",
                "name": "用户自建专线",
                "kind": "maccms_xml",
                "endpoint": "https://my-family-vod.example.net/api.php/provide/vod/at/xml/",
                "enabled": True,
                "is_builtin": False,
                "role": "both",
            },
        ],
        "subscriptions": ["https://subs.example.net/cinema.json"],
    }
    store = CinemaSourceStore(legacy_dir)
    store.path.write_text(json.dumps(legacy_payload, ensure_ascii=False), encoding="utf-8")

    migrated = store.load()
    by_id = {s.id: s for s in migrated}

    # Merged total includes all 54 built-ins + 1 user custom source = 55 (>= 50)
    assert len(migrated) == len(default_cinema_sources()) + 1
    assert len(migrated) >= 51
    # User manual disable & custom source & subscriptions preserved untouched
    assert by_id["vod_dytt"].enabled is False
    assert by_id["user_private_cdn"].enabled is True
    assert by_id["user_private_cdn"].kind == "maccms_xml"
    assert by_id["user_private_cdn"].is_builtin is False
    # New v1.1.0 built-ins (both JSON and XML) seamlessly merged in
    assert "vod_lzi_xml" in by_id and by_id["vod_lzi_xml"].enabled is True
    assert "vod_jyzy_cdn" in by_id and by_id["vod_jyzy_cdn"].enabled is True
    assert "vod_baofeng" in by_id and by_id["vod_baofeng"].enabled is True
    assert store.load_subscriptions() == ["https://subs.example.net/cinema.json"]

    # On-disk file is stamped with current builtin_rev so future loads stay deterministic
    saved_doc = json.loads(store.path.read_text(encoding="utf-8"))
    assert saved_doc["schema"] == CINEMA_STORE_SCHEMA
    assert saved_doc["builtin_rev"] == CINEMA_BUILTIN_CATALOG_REV


# ==============================================================================
# 4. Two-Wave <0.9s Streaming Search (`on_partial` <0.3s), EWMA + Soft Health Router & Pooled Sessions
# ==============================================================================


def test_s09_ewma_tiering_soft_health_router_and_wave1_top6_fast_partition(monkeypatch: pytest.MonkeyPatch) -> None:
    pool = [
        CinemaSource(f"src_{i}", f"节点{i}", "maccms_json", f"https://n{i}.example.org/api")
        for i in range(10)
    ]
    # Record 4 slow (>=1.4s) and 6 fast (<1.0s) latencies via internal EWMA + soft source_health_router
    record_source_health("src_0", ok=True, latency_ms=1900)
    record_source_health("src_1", ok=True, latency_ms=2400)
    record_source_health("src_2", ok=True, latency_ms=1450)
    record_source_health("src_3", ok=False, latency_ms=3000)

    record_source_health("src_4", ok=True, latency_ms=420)
    record_source_health("src_5", ok=True, latency_ms=180)
    record_source_health("src_6", ok=True, latency_ms=610)
    record_source_health("src_7", ok=True, latency_ms=290)

    # Inject a soft cozone.core.source_health_router module providing EWMA for src_8 (150ms) and src_9 (510ms)
    fake_router = ModuleType("cozone.core.source_health_router")
    router_recorded: list[tuple[str, bool, int]] = []
    fake_latencies = {"src_8": 150, "src_9": 510}
    fake_router.get_source_latency_ms = lambda domain, sid=None: fake_latencies.get(sid if sid is not None else domain, 0)  # type: ignore[attr-defined]
    fake_router.record_source_health = lambda domain, sid, *, ok, latency_ms=0: router_recorded.append((sid, ok, latency_ms))  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "cozone.core.source_health_router", fake_router)

    record_source_health("src_5", ok=True, latency_ms=170)
    assert router_recorded and router_recorded[-1][0] == "src_5"
    assert effective_source_latency_ms("src_8") == 150

    wave1, wave2 = partition_search_waves(pool, wave1_size=6, fast_threshold_ms=1000)
    wave1_ids = [s.id for s in wave1]
    wave2_ids = [s.id for s in wave2]

    assert len(wave1_ids) == 6
    assert set(wave1_ids) == {"src_4", "src_5", "src_6", "src_7", "src_8", "src_9"}
    # Fastest nodes lead Wave-1 in ascending EWMA order
    assert wave1_ids[0] == "src_8"
    assert wave1_ids[1] == "src_5"
    assert set(wave2_ids) == {"src_0", "src_1", "src_2", "src_3"}


def test_s09_two_wave_streaming_on_partial_triggers_under_0_3s_and_merges_lowest_latency_route_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Put slow Wave-2 sources FIRST in input list to prove EWMA Wave-1 scheduling + low-latency route promotion!
    slow_sources = [
        CinemaSource(f"slow_{i}", f"慢源{i}", "maccms_json", f"https://slow{i}.example.org/api")
        for i in range(4)
    ]
    fast_sources = [
        CinemaSource(
            f"fast_{i}",
            f"快源{i}",
            "maccms_xml" if i % 2 == 1 else "maccms_json",
            f"https://fast{i}.example.org/api",
        )
        for i in range(6)
    ]
    for idx, s in enumerate(slow_sources):
        record_source_health(s.id, ok=True, latency_ms=1650 + idx * 120)
    for idx, s in enumerate(fast_sources):
        record_source_health(s.id, ok=True, latency_ms=110 + idx * 35)

    slow_release = threading.Event()
    slow_finished = threading.Event()

    def _mock_fetch_catalog(src: CinemaSource, *, keyword: str = "", **_kwargs):
        if src.id.startswith("fast_"):
            time.sleep(0.015)
            ep = PlayEpisode("第01集", f"https://cdn.{src.id}.example.org/fanren/ep1.m3u8", 0)
            rt = PlayRoute(f"{src.name} · m3u8", src.id, src.name, (ep,), quality="1080P")
            return [
                CinemaItem(
                    key=make_item_key("凡人修仙传", "2025"),
                    title="凡人修仙传",
                    source_id=src.id,
                    source_name=src.name,
                    year="2025",
                    category="动漫",
                    routes=(rt,),
                )
            ], []

        # Slow Wave-2 source takes ~0.42s and returns a variant title formatting of the exact same title+year
        slow_release.wait(timeout=0.42)
        slow_finished.set()
        ep = PlayEpisode("第01集", f"https://cdn.{src.id}.example.org/fanren/ep1.m3u8", 0)
        rt = PlayRoute(f"{src.name} · m3u8", src.id, src.name, (ep,), quality="1080P")
        return [
            CinemaItem(
                key=make_item_key("《凡人修仙传》1080p", "2025"),
                title="《凡人修仙传》1080p",
                source_id=src.id,
                source_name=src.name,
                year="2025",
                poster_url="https://img.example.org/fanren.jpg",
                category="动漫",
                routes=(rt,),
            )
        ], []

    monkeypatch.setattr(cinema_providers, "fetch_cinema_catalog", _mock_fetch_catalog)

    partial_events: list[tuple[float, bool, list[CinemaItem]]] = []
    t0 = time.perf_counter()

    def _on_partial(items_snapshot: list[CinemaItem]) -> None:
        elapsed = time.perf_counter() - t0
        partial_events.append((elapsed, slow_finished.is_set(), list(items_snapshot)))

    final_items, statuses, _filtered = search_cinema_sources(
        [*slow_sources, *fast_sources],
        "凡人修仙传",
        timeout=1.5,
        on_partial=_on_partial,
    )
    total_elapsed = time.perf_counter() - t0

    assert partial_events, "Expected Wave-1 on_partial callback to trigger"
    first_elapsed, slow_was_done_on_first, first_snap = partial_events[0]
    # Wave-1 fast partial MUST trigger in < 0.3s BEFORE slow Wave-2 sources finish!
    assert first_elapsed < 0.30, f"Wave-1 on_partial took {first_elapsed:.3f}s (expected < 0.30s)"
    assert slow_was_done_on_first is False, "Wave-1 on_partial must fire before slow Wave-2 sources return"
    assert len(first_snap) == 1 and first_snap[0].playable is True
    assert first_snap[0].routes[0].source_id.startswith("fast_")

    # Final merged result combines Wave-1 + Wave-2 routes under 0.9s with lowest-latency route at index 0!
    assert total_elapsed < 0.90, f"Two-wave full search took {total_elapsed:.3f}s (expected < 0.90s)"
    assert len(final_items) == 1
    merged_item = final_items[0]
    assert merged_item.poster_url == "https://img.example.org/fanren.jpg"
    assert len(merged_item.routes) == len(fast_sources) + len(slow_sources)
    assert merged_item.routes[0].source_id == "fast_0"
    assert merged_item.routes[0].latency_ms <= merged_item.routes[-1].latency_ms
    assert merged_item.routes[-1].source_id.startswith("slow_")
    assert len(statuses) == len(fast_sources) + len(slow_sources)


def test_s09_session_connection_pool_reuse_and_curated_vertical_xml_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) Pooled requests.Session reuse across concurrent threads in both cinema_providers and cinema_curated
    prov_sessions: list[requests.Session] = []
    cur_sessions: list[requests.Session] = []

    def _grab_sessions() -> None:
        prov_sessions.append(cinema_providers._get_pooled_session(None))
        cur_sessions.append(cinema_curated._get_curated_session(None))

    threads = [threading.Thread(target=_grab_sessions) for _ in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()

    assert len({id(s) for s in prov_sessions}) == 1, "cinema_providers should reuse one pooled Session across threads"
    assert len({id(s) for s in cur_sessions}) == 1, "cinema_curated should reuse one pooled Session across threads"

    # 2) Direct route latency sorting helper promotes fast route over slow route on merged items
    slow_rt = PlayRoute("慢线", "s_slow", "慢源", (PlayEpisode("第01集", "https://s.example.org/1.m3u8", 0),), latency_ms=1750)
    fast_rt = PlayRoute("快线", "s_fast", "快源", (PlayEpisode("第01集", "https://f.example.org/1.m3u8", 0),), latency_ms=145)
    ranked_item = sort_item_routes_by_latency(
        CinemaItem("k|2026", "测试剧", "s_slow", "慢源", year="2026", routes=(slow_rt, fast_rt))
    )
    assert [r.source_id for r in ranked_item.routes] == ["s_fast", "s_slow"]

    merged_list = merge_and_rank_cinema_items(
        [
            CinemaItem("k|2026", "测试剧", "s_slow", "慢源", year="2026", routes=(slow_rt,)),
            CinemaItem("k|2026", "测试剧", "s_fast", "快源", year="2026", routes=(fast_rt,)),
        ]
    )
    assert len(merged_list) == 1 and merged_list[0].routes[0].source_id == "s_fast"

    # 3) cinema_curated.fetch_maccms_vertical_items supports maccms_xml sources and emits on_partial
    xml_vod = CinemaSource("vod_xml_v", "动漫XML源", "maccms_xml", "https://xmlv.example.org/api.php/provide/vod/at/xml/")
    record_source_health("vod_xml_v", ok=True, latency_ms=210)
    ep = PlayEpisode("第01期", "https://cdn.example.org/variety1.m3u8", 0)
    rt = PlayRoute("动漫XML源 · m3u8", "vod_xml_v", "动漫XML源", (ep,), quality="1080P")

    def _fake_vertical_cat(src: CinemaSource, *, category: str = "", **_kw):
        if not category:
            return [], [CinemaCategory("31", "大陆综艺", src.id)]
        return [
            CinemaItem(
                key="xiren|2025",
                title="喜人奇妙夜 第二季",
                source_id=src.id,
                source_name=src.name,
                year="2025",
                category="大陆综艺",
                routes=(rt,),
            )
        ], []

    monkeypatch.setattr(cinema_providers, "fetch_cinema_catalog", _fake_vertical_cat)
    curated_partials: list[int] = []
    v_items = cinema_curated.fetch_maccms_vertical_items(
        "variety",
        sources=[xml_vod],
        base_dir=tmp_path,
        force_refresh=True,
        on_partial=lambda snap, dn, tn: curated_partials.append(len(snap)),
    )
    assert len(v_items) == 1 and v_items[0].playable is True
    assert curated_partials == [1]
