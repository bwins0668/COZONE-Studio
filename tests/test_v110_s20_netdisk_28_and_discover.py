"""v1.1.0 S20 tests: 28+ netdisk source pool, 15-min dead-source circuit breaker,
deep multi-netdisk link/code parsing, two-wave streaming Discover UI, and 0 orphan popups."""
from __future__ import annotations

import base64
import json
from pathlib import Path
import re
import threading
import time
from types import SimpleNamespace
from urllib.parse import quote

import pytest
import requests
from PySide6.QtCore import QEvent, QObject
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication, QWidget

from cozone.core import settings as _settings
from cozone.core.netdisk_search_adapters import (
    build_pansou_search_url,
    parse_detail_page_html,
    parse_discourse_response,
    parse_rss_atom_response,
    parse_wp_json_response,
    reset_runtime_dead_breaker,
    search_netdisk_sources,
)
from cozone.core.netdisk_search_models import (
    VALIDITY_UNKNOWN,
    VALIDITY_VALID,
    NetdiskHit,
    NetdiskSource,
)
from cozone.core.netdisk_search_store import (
    STORE_SCHEMA,
    NetdiskSourceStore,
    curated_netdisk_source_presets,
    default_netdisk_sources,
    validate_source_pack_entry,
)
from cozone.core.netdisk_source_health import (
    DEAD_SOURCE_COOLDOWN_SECS,
    NetdiskSourceCircuitBreaker,
    NetdiskSourceHealth,
    is_dead_source_error,
)
from cozone.gui.studio.netdisk_search_widget import NetdiskSearchWidget
from cozone.gui.studio.page_discover import DiscoverHubPage
from cozone.gui.studio.theme import studio_theme
from tests import qt_helpers

LEGACY_11_IDS: frozenset[str] = frozenset({
    "pansearch_me",
    "pansou_public",
    "mpyit_wp",
    "ghxi_wp",
    "s423down_web",
    "xzys_web",
    "pansou_local",
    "tg_netdisk_custom",
    "github_lanzou",
    "iplaysoft_rss",
    "discourse_custom",
})


@pytest.fixture
def app(request):
    return qt_helpers.qapp(request)


def _flush(qapp: QApplication, ticks: int = 5) -> None:
    for _ in range(ticks):
        qapp.processEvents()


def _wait_until(qapp: QApplication, predicate, *, timeout_s: float = 4.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        _flush(qapp, 2)
        if predicate():
            return True
        time.sleep(0.015)
    _flush(qapp, 3)
    return bool(predicate())


def _make_stub_host(tmp_path: Path):
    toasts: list[str] = []
    return SimpleNamespace(
        toasts=toasts,
        toast_requested=SimpleNamespace(emit=toasts.append),
        tasks_updated=SimpleNamespace(emit=lambda: None),
        _tasks_dirty=False,
        s=SimpleNamespace(
            captions=False,
            out_dir=str(tmp_path),
            proxy_for=lambda _k: None,
            cookie_spec=lambda _p: "",
            cookie_choice=lambda _p: SimpleNamespace(mode="none"),
            reserve_gb=lambda: 1.0,
        ),
        sched=SimpleNamespace(admit=lambda *_a, **_kw: SimpleNamespace(created=True, task_id="t_s20")),
        proxy_manager=lambda: SimpleNamespace(acquire=lambda: None),
        admit_text=lambda *_a, **_kw: (1, 0, []),
    )


def test_builtin_netdisk_source_pool_reaches_28_plus_and_preserves_legacy_11(tmp_path: Path) -> None:
    defaults = default_netdisk_sources()
    presets = curated_netdisk_source_presets()
    default_ids = [s.id for s in defaults]
    combined_ids = {s.id for s in (*defaults, *presets)}

    assert len(defaults) >= 28, f"Expected >= 28 built-in netdisk sources, got {len(defaults)}"
    assert len(default_ids) == len(set(default_ids)), "Duplicate IDs in default_netdisk_sources()"
    assert len(combined_ids) >= 38
    assert LEGACY_11_IDS.issubset(set(default_ids)), "Legacy 11 built-in source IDs must never be removed"
    assert not any(s.enabled and s.needs_proxy for s in defaults), "Default-enabled sources must be proxy-free"

    enabled_defaults = [s for s in defaults if s.enabled]
    assert len(enabled_defaults) >= 22

    # Every public built-in source must pass HTTPS & SSRF validation
    for src in defaults:
        if src.id == "pansou_local":
            validate_source_pack_entry(src, allow_private=True)
        else:
            validate_source_pack_entry(src, allow_private=False)

    # Legacy schema-4 netdisk_sources.json upgrades non-destructively to schema 5 with >= 28 sources
    legacy_path = tmp_path / "netdisk_sources.json"
    legacy_sources = [s.to_dict() for s in defaults if s.id in LEGACY_11_IDS]
    legacy_path.write_text(
        json.dumps({"schema": 4, "sources": legacy_sources, "history": ["PotPlayer"]}, ensure_ascii=False),
        encoding="utf-8",
    )
    store = NetdiskSourceStore(tmp_path)
    migrated = store.load()
    assert len(migrated) >= 28
    assert LEGACY_11_IDS.issubset({s.id for s in migrated})
    saved_raw = json.loads(legacy_path.read_text(encoding="utf-8"))
    assert saved_raw["schema"] == STORE_SCHEMA
    assert store.load_history() == ("PotPlayer",)


def test_deep_multi_netdisk_domains_and_scoped_extraction_codes_plus_pansou_query_params() -> None:
    src_wp = NetdiskSource(id="wp_test", name="WP测试", kind="wp_json", endpoint="https://example.org/wp-json/wp/v2/posts")
    b64_quark = base64.urlsafe_b64encode(b"https://pan.quark.cn/s/qkBase64#/list/share?pwd=qb64").decode("ascii")
    enc_ali = quote("https://www.alipan.com/s/aliJump99", safe="")

    wp_payload = [
        {
            "id": 101,
            "date": "2026-12-10T10:30:00",
            "title": {"rendered": "全网盘多域名测试包 [2.4 GB]"},
            "content": {
                "rendered": (
                    f'<p>1. 夸克跳转：<a href="https://blog.example.org/go?url={b64_quark}">夸克分流</a></p>'
                    f'<p>2. 阿里云盘：<a href="https://blog.example.org/redirect?target={enc_ali}">阿里分流</a> 提取码【ali8】</p>'
                    '<p>3. 阿里旧域：https://www.aliyundrive.com/s/aliOld77 无需提取码</p>'
                    '<p>4. 百度网盘：<a href="https://pan.baidu.com/s/1bdShare88" data-pwd="bd99">百度下载</a></p>'
                    '<p>5. 123新域A：https://www.123684.com/s/12ab-684cd 提取码：p684</p>'
                    '<p>6. 123新域B：123865.com/s/12ef-865gh#pwd=p865</p>'
                    '<p>7. UC网盘：<a href="https://drive.uc.cn/s/ucShare55">UC直连</a>（访问码：uc55）</p>'
                    '<p>8. 迅雷云盘：https://pan.xunlei.com/s/VOxunlei11 提取码[xl22]</p>'
                    '<p>9. 蓝奏镜像：https://wwwx.lanzv.com/iLanzv33 密码：lz44</p>'
                    '<p>10. 移动云盘：https://caiyun.139.com/m/i?139share66 口令: yd77</p>'
                    '<p>解压密码：archive_only_999</p>'
                )
            },
        }
    ]
    wp_hits = parse_wp_json_response(wp_payload, src_wp)
    by_url = {h.url: h for h in wp_hits}

    assert by_url["https://pan.quark.cn/s/qkBase64#/list/share"].platform == "quark"
    assert by_url["https://pan.quark.cn/s/qkBase64#/list/share"].password == "qb64"

    assert by_url["https://www.alipan.com/s/aliJump99"].platform == "aliyun"
    assert by_url["https://www.alipan.com/s/aliJump99"].password == "ali8"

    # Passwordless link right above a passworded link must NEVER absorb the next line's password or archive password!
    assert by_url["https://www.aliyundrive.com/s/aliOld77"].platform == "aliyun"
    assert by_url["https://www.aliyundrive.com/s/aliOld77"].password == ""

    assert by_url["https://pan.baidu.com/s/1bdShare88"].platform == "baidu"
    assert by_url["https://pan.baidu.com/s/1bdShare88"].password == "bd99"

    assert by_url["https://www.123684.com/s/12ab-684cd"].platform == "pan123"
    assert by_url["https://www.123684.com/s/12ab-684cd"].password == "p684"

    assert by_url["https://123865.com/s/12ef-865gh"].platform == "pan123"
    assert by_url["https://123865.com/s/12ef-865gh"].password == "p865"

    assert by_url["https://drive.uc.cn/s/ucShare55"].platform == "uc"
    assert by_url["https://drive.uc.cn/s/ucShare55"].password == "uc55"

    assert by_url["https://pan.xunlei.com/s/VOxunlei11"].platform == "xunlei"
    assert by_url["https://pan.xunlei.com/s/VOxunlei11"].password == "xl22"

    assert by_url["https://wwwx.lanzv.com/iLanzv33"].platform == "lanzou"
    assert by_url["https://wwwx.lanzv.com/iLanzv33"].password == "lz44"

    assert by_url["https://caiyun.139.com/m/i?139share66"].platform == "cloud139"
    assert by_url["https://caiyun.139.com/m/i?139share66"].password == "yd77"

    # RSS & Discourse & Detail HTML also share the deep multi-domain parser
    rss_xml = (
        "<rss version='2.0'><channel><item><title>4K原盘合集</title>"
        "<description><![CDATA[<p>123盘：https://www.123684.com/s/rss-684 提取码【r684】</p>"
        "<p>UC盘：drive.uc.cn/s/rssUc1（提取码:uc99）</p>]]></description>"
        "</item></channel></rss>"
    )
    rss_hits = parse_rss_atom_response(rss_xml, src_wp)
    assert {(h.platform, h.password) for h in rss_hits} == {("pan123", "r684"), ("uc", "uc99")}

    disc_hits = parse_discourse_response(
        {
            "topics": [{"id": 9, "title": "小众分享"}],
            "posts": [{
                "topic_id": 9,
                "cooked": (
                    "<p>阿里：https://alipan.com/s/discAli1 无需提取码</p>"
                    "<p>移动：https://yun.139.com/shareweb/#/w/i/disc139 访问码【m139】</p>"
                ),
            }],
        },
        src_wp,
    )
    assert {(h.platform, h.password) for h in disc_hits} == {("aliyun", ""), ("cloud139", "m139")}

    dt_hits = parse_detail_page_html(
        "<h1>详情资源</h1><div data-url='https://pan.quark.cn/s/dataUrl1' data-code='du11'>下载</div>",
        src_wp,
    )
    assert len(dt_hits) == 1 and dt_hits[0].platform == "quark" and dt_hits[0].password == "du11"

    # PanSou query parameter builder & POST-400 -> GET?kw=...&res=merge automatic recovery
    built_u = build_pansou_search_url(
        "https://so.252035.xyz/api/search",
        "星际穿越 4K",
        target_platforms={"quark", "pan123"},
    )
    assert "kw=" in built_u and "res=merge" in built_u and "cloud_types=123%2Cquark" in built_u

    ps_src = NetdiskSource(
        id="pansou_get_only",
        name="PanSou节点",
        kind="pansou_api",
        endpoint="https://pansou-node.example.org/api/search",
    )
    seen_calls: list[tuple[str, str]] = []

    def _pansou_400_on_post(url: str, **kwargs):
        method = str(kwargs.get("method") or "GET").upper()
        seen_calls.append((method, url))
        if method == "POST":
            return 400, '{"code":400,"message":"missing query param kw"}', url
        assert "kw=PotPlayer" in url and "res=merge" in url
        body = json.dumps({
            "code": 0,
            "data": {
                "merged_by_type": {
                    "123": [{"url": "https://www.123684.com/s/ps-123", "password": "k123", "note": "PotPlayer 64位"}]
                }
            },
        })
        return 200, body, url

    ps_hits, ps_states = search_netdisk_sources([ps_src], "PotPlayer", fetcher=_pansou_400_on_post)
    assert ps_states["pansou_get_only"]["state"] == "ok"
    assert len(ps_hits) == 1 and ps_hits[0].platform == "pan123" and ps_hits[0].password == "k123"
    assert [m for m, _ in seen_calls] == ["POST", "GET"]


def test_dead_pansearch_connection_error_trips_15min_circuit_breaker_and_skips_second_search(tmp_path: Path) -> None:
    reset_runtime_dead_breaker()
    assert is_dead_source_error("ConnectionError: Failed to establish a new connection")
    assert is_dead_source_error("HTTP 403")
    assert is_dead_source_error("RSS HTTP 404")
    assert not is_dead_source_error("HTTP 502")
    assert not is_dead_source_error("Read timed out")

    now_clock = [10_000.0]
    health = NetdiskSourceHealth(tmp_path)
    cb = NetdiskSourceCircuitBreaker(health=health, clock=lambda: now_clock[0])

    dead_pansearch = NetdiskSource(
        id="pansearch_me",
        name="PanSearch",
        kind="pansearch_web",
        endpoint="https://www.pansearch.me/search",
    )
    fast_wp = NetdiskSource(
        id="luochen_wp",
        name="落尘之木",
        kind="wp_json",
        endpoint="https://www.luochenzhimu.com/wp-json/wp/v2/posts",
    )
    pansearch_attempts = [0]

    def _mock_net(url: str, **_kwargs):
        if "pansearch.me" in url:
            pansearch_attempts[0] += 1
            time.sleep(0.18)
            raise requests.ConnectionError("HTTPSConnectionPool(host='www.pansearch.me', port=443): Connection refused")
        payload = json.dumps([
            {
                "id": 1,
                "date": "2026-12-12T08:00:00",
                "title": {"rendered": "开源影音工具包"},
                "content": {"rendered": '<a href="https://pan.quark.cn/s/liveOk1">夸克</a> 提取码：qk11'},
            }
        ])
        return 200, payload, url

    # 1st search: pansearch_me hits ConnectionError once -> immediately trips 15-min open_circuit
    hits1, states1 = search_netdisk_sources(
        [dead_pansearch, fast_wp],
        "影音",
        fetcher=_mock_net,
        circuit_breaker=cb,
    )
    assert len(hits1) == 1 and hits1[0].password == "qk11"
    assert pansearch_attempts[0] == 1
    assert states1["pansearch_me"]["state"] == "error"
    assert states1["pansearch_me"]["circuit_status"] == "open_circuit"
    snap = cb.snapshot("pansearch_me", now=now_clock[0])
    assert snap["status"] == "open_circuit"
    assert snap["cooldown_remaining_s"] == pytest.approx(DEAD_SOURCE_COOLDOWN_SECS, abs=2.0)
    assert health.is_cooled_down("pansearch_me", now=now_clock[0] + 60.0) is True

    # 2nd search (within 15 min): pansearch_me is skipped immediately in ~0ms without calling fetcher!
    now_clock[0] += 120.0
    t0 = time.monotonic()
    hits2, states2 = search_netdisk_sources(
        [dead_pansearch, fast_wp],
        "影音",
        fetcher=_mock_net,
        circuit_breaker=cb,
    )
    elapsed_2nd = time.monotonic() - t0
    assert pansearch_attempts[0] == 1, "Cooled-down dead source must not be called on 2nd search"
    assert states2["pansearch_me"]["state"] == "open_circuit"
    assert elapsed_2nd < 0.08, f"2nd search should not be slowed by dead source, took {elapsed_2nd:.3f}s"
    assert len(hits2) == 1

    # Also verify bare search_netdisk_sources (without passing circuit_breaker) auto-fuses dead sources
    bare_attempts = [0]

    def _bare_net(url: str, **_kwargs):
        if "pansearch.me" in url:
            bare_attempts[0] += 1
            raise requests.ConnectionError("Connection refused")
        return 200, "[]", url

    _, bare_st1 = search_netdisk_sources([dead_pansearch, fast_wp], "测试", fetcher=_bare_net)
    assert bare_st1["pansearch_me"]["state"] == "error"
    assert bare_attempts[0] == 1
    _, bare_st2 = search_netdisk_sources([dead_pansearch, fast_wp], "测试", fetcher=_bare_net)
    assert bare_st2["pansearch_me"]["state"] == "open_circuit"
    assert bare_attempts[0] == 1
    reset_runtime_dead_breaker()


def test_two_wave_streaming_on_partial_smart_top_pinning_zero_orphan_popups_and_screenshots(
    app: QApplication,
    tmp_path: Path,
    monkeypatch,
) -> None:
    # Static guard: 0 setParent(None) in whitelisted GUI files & 0 hardcoded hex in discover_admission.py
    studio_dir = Path(__file__).resolve().parents[1] / "cozone" / "gui" / "studio"
    for fname in ("netdisk_search_widget.py", "page_discover.py", "netdisk_sources_dialog.py"):
        src_txt = (studio_dir / fname).read_text(encoding="utf-8")
        assert "setParent(None)" not in src_txt, f"{fname} must not contain bare setParent(None)"
    adm_txt = (studio_dir / "discover_admission.py").read_text(encoding="utf-8")
    assert re.findall(r"#[0-9a-fA-F]{3,8}\b", adm_txt) == [], "discover_admission.py must have 0 hardcoded hex literals"

    monkeypatch.setattr(_settings, "app_dir", lambda: tmp_path)
    monkeypatch.setenv("OG_DISABLE_AUTO_PROBE", "1")

    # Configure 3 fast Wave-1 sources + 1 slow Wave-2 source gated on wave2_gate
    wave2_gate = threading.Event()
    wave1_done = threading.Event()
    test_sources = (
        NetdiskSource(
            id="fast_wp_1",
            name="落尘之木软件库",
            kind="wp_json",
            endpoint="https://fast1.example.org/wp-json/wp/v2/posts",
        ),
        NetdiskSource(
            id="fast_disc_2",
            name="小众软件社区",
            kind="discourse_api",
            endpoint="https://fast2.example.org/search.json?q={keyword}",
        ),
        NetdiskSource(
            id="slow_pansou_3",
            name="PanSou聚合慢源",
            kind="pansou_api",
            endpoint="https://slow3.example.org/api/search",
        ),
    )
    store = NetdiskSourceStore(tmp_path)
    assert store.save(test_sources, history=["PotPlayer", "星际穿越 4K", "书格古籍"]) is True

    def _two_wave_fetcher(url: str, **_kwargs):
        if "fast1.example.org" in url:
            body = json.dumps([
                {
                    "id": 11,
                    "date": "2026-12-12T10:00:00",
                    "title": {"rendered": "星际穿越 Interstellar 4K HDR 无提取码散链.mkv [18.5 GB]"},
                    "content": {"rendered": '<p><a href="https://pan.baidu.com/s/1uncodedBaidu">百度散链</a> 无需提取码</p>'},
                },
                {
                    "id": 12,
                    "date": "2026-12-13T09:00:00",
                    "title": {"rendered": "星际穿越 Interstellar 2160p Remux 双语特效字幕.mkv [36.2 GB]"},
                    "content": {
                        "rendered": (
                            '<p>123云盘：<a href="https://www.123684.com/s/inter-684">高速直下</a> 提取码【k684】</p>'
                            '<p>夸克网盘：<a href="https://pan.quark.cn/s/interQuark1">夸克原盘</a> 提取码：qk99</p>'
                        )
                    },
                },
            ])
            return 200, body, url
        if "fast2.example.org" in url:
            wave1_done.set()
            body = json.dumps({
                "topics": [{"id": 77, "title": "星际穿越 IMAX 珍藏原声+蓝光花絮 [12.8 GB]"}],
                "posts": [{
                    "topic_id": 77,
                    "created_at": "2026-12-13T11:20:00Z",
                    "cooked": (
                        '<p>阿里云盘：<a href="https://www.alipan.com/s/interAli88">阿里分享</a> 提取码：al88</p>'
                        '<p>蓝奏免登字幕包：<a href="https://wwa.lanzoum.com/iSubPack1">字幕下载</a> 密码：sub1</p>'
                    ),
                }],
            })
            return 200, body, url
        # Slow Wave-2 source waits until wave1 UI assertions & Obsidian screenshot are captured
        wave2_gate.wait(timeout=4.0)
        body = json.dumps({
            "code": 0,
            "data": {
                "merged_by_type": {
                    "uc": [{
                        "url": "https://drive.uc.cn/s/interUcWave2",
                        "password": "uc22",
                        "note": "星际穿越 4K 杜比视界 UC 备份盘 [28.0 GB]",
                        "datetime": "2026-12-13T12:00:00Z",
                    }],
                }
            },
        })
        return 200, body, url

    host = _make_stub_host(tmp_path)
    orig_theme = studio_theme.name
    studio_theme.apply("obsidian", app=app)
    page = DiscoverHubPage(host)
    page.resize(1180, 760)
    page.show()
    page.ensure_tab("netdisk")
    _flush(app)

    nd_widget: NetdiskSearchWidget = page._widgets["netdisk"]  # type: ignore[assignment]
    nd_widget._fetcher = _two_wave_fetcher
    # Pre-seedprobe cache so inter-684 is VALID + coded -> must be pinned to row 0!
    from cozone.core.share_probe import ShareProbeResult

    valid_123_hit = NetdiskHit(platform="pan123", title="x", url="https://www.123684.com/s/inter-684", password="k684")
    nd_widget._probe_cache.put(
        ShareProbeResult(
            key=valid_123_hit.key,
            url=valid_123_hit.url,
            platform="pan123",
            validity=VALIDITY_VALID,
            reason="分享在线有效",
            verified_at=time.time(),
        )
    )

    # Install global QEvent.Type.Show monitor to catch ANY orphan top-level popup window
    orphan_popups: list[str] = []

    class _TopLevelShowWatch(QObject):
        def eventFilter(self, watched, event):  # noqa: N802
            if event.type() == QEvent.Type.Show and isinstance(watched, QWidget):
                if watched is not page and watched.isWindow():
                    orphan_popups.append(f"{type(watched).__name__}:{watched.objectName()}:{watched.windowTitle()}")
            return False

    watcher = _TopLevelShowWatch()
    app.installEventFilter(watcher)
    screens_dir = Path(r"D:\cozone-build\verify-110\screens")
    target_screens_dir = screens_dir if screens_dir.is_dir() else tmp_path

    try:
        # Stress continuous history chip refreshes on both DiscoverHubPage & NetdiskSearchWidget
        for idx in range(8):
            kw_item = f"历史词条_{idx}"
            nd_widget._store.record_history(kw_item)
            nd_widget._refresh_history_chips()
            page.search_history_bar.set_items([f"全网词_{j}" for j in range(idx + 1)])
            page.refresh_search_history()
            _flush(app, 3)
        nd_widget._remove_search_history_item("历史词条_0")
        _flush(app, 3)
        assert orphan_popups == [], f"Orphan top-level popups detected during history refresh: {orphan_popups}"

        # Start two-wave search while slow_pansou_3 is held by wave2_gate
        page.search_keyword("星际穿越 4K", tab="netdisk")
        assert _wait_until(
            app,
            lambda: wave1_done.is_set() and nd_widget.table.rowCount() >= 4,
            timeout_s=3.5,
        ), "Wave-1 fast sources did not stream partial hits onto table before Wave-2 completed"

        # Wave 1 is ALREADY on screen while Wave 2 is still in flight!
        assert nd_widget._search_worker is not None, "Wave-2 worker should still be running"
        assert nd_widget.results_stack.currentWidget() is nd_widget.table
        assert page.loading_shimmer.isHidden() is True
        status_wave1 = nd_widget.status_lbl.text()
        assert re.search(r"已响应\s+[12]/3\s+源\s*·\s*找到\s+\d+\s+条", status_wave1), status_wave1
        assert "已响应" in page.tab_stream_status("netdisk")

        # Verify valid + extraction-code hit (123684 / k684) is smart-pinned at row 0, and uncoded hit sinks below coded hits
        top_hit = nd_widget.table.item(0, 0).data()
        assert isinstance(top_hit, NetdiskHit)
        assert top_hit.url == "https://www.123684.com/s/inter-684"
        assert top_hit.password == "k684"
        assert top_hit.validity == VALIDITY_VALID
        row_codes = [nd_widget.table.item(r, 2).text() for r in range(nd_widget.table.rowCount())]
        assert row_codes[0] == "k684"
        assert row_codes[-1] == "—", f"Passwordless hit should rank below coded hits, got {row_codes}"

        # Capture Obsidian screenshot of NetdiskSearchWidget during/with populated hits
        _flush(app, 4)
        obsidian_png = target_screens_dir / "S20_netdisk_obsidian.png"
        pix_obs = nd_widget.grab()
        assert pix_obs.save(str(obsidian_png), "PNG") is True
        img_obs = QImage(str(obsidian_png))
        assert not img_obs.isNull() and img_obs.width() >= 900 and img_obs.height() >= 500

        # Release Wave 2 and verify seamless completion + merge
        wave2_gate.set()
        assert _wait_until(
            app,
            lambda: nd_widget._search_worker is None and nd_widget.table.rowCount() >= 6,
            timeout_s=3.5,
        )
        assert "已响应 3/3 源" in nd_widget.status_lbl.text()

        # Switch to Alabaster light theme and capture Unified Discover Hub screenshot
        studio_theme.apply("alabaster", app=app)
        _flush(app, 5)
        alabaster_png = target_screens_dir / "S20_discover_alabaster.png"
        pix_ala = page.grab()
        assert pix_ala.save(str(alabaster_png), "PNG") is True
        img_ala = QImage(str(alabaster_png))
        assert not img_ala.isNull() and img_ala.width() >= 1100 and img_ala.height() >= 700

        # Trigger one more consecutive search & history refresh under show watcher -> still 0 orphan popups!
        page.search_keyword("PotPlayer 便携版", tab="netdisk")
        assert _wait_until(app, lambda: nd_widget._search_worker is None, timeout_s=3.5)
        assert orphan_popups == [], f"Orphan top-level popups detected during consecutive searches: {orphan_popups}"
    finally:
        wave2_gate.set()
        app.removeEventFilter(watcher)
        studio_theme.apply(orig_theme, app=app)
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush(app, 4)
