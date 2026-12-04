"""Tests for Discover Hub Phase 1-3 expansion: 6-Netdisk aggregation, BT Torznab/RSS, Lanzou, validity check, OmniBar."""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from cozone.core.netdisk_search_adapters import (
    check_netdisk_link_validity,
    parse_github_lanzou_response,
    parse_pansearch_html,
    parse_pansou_response,
    parse_tg_channel_html,
    parse_wp_json_response,
    search_netdisk_sources,
)
from cozone.core.netdisk_search_models import (
    NETDISK_PLATFORMS,
    VALIDITY_CHALLENGE,
    VALIDITY_EXPIRED,
    VALIDITY_UNKNOWN,
    VALIDITY_VALID,
    NetdiskHit,
    NetdiskSource,
    merge_netdisk_hits,
)
from cozone.core.netdisk_search_store import NetdiskSourceStore, default_netdisk_sources
from cozone.core.resource_models import ResourceSource, source_id
from cozone.core.resource_parsers import parse_page
from cozone.core.settings import Settings, tasks_file
from cozone.gui.resource_sources_dialog import ResourceSourcesDialog, _AddBtFeedDialog
from cozone.gui.studio.netdisk_search_widget import NetdiskSearchWidget, NetdiskSourcesDialog
from cozone.gui.studio.window import StudioWindow
from tests import qt_helpers


@pytest.fixture(scope="module")
def app(request):
    return qt_helpers.qapp(request)


def _flush(app_inst: QApplication, ticks: int = 4) -> None:
    for _ in range(ticks):
        app_inst.processEvents()


def test_netdisk_models_store_and_dedup(tmp_path: Path):
    # Lanzou mirror domains normalize to same canonical key
    h1 = NetdiskHit(platform="lanzou", title="工具箱", url="https://wwi.lanzoui.com/iAbc1234", password="", source_name="TG")
    h2 = NetdiskHit(platform="lanzou", title="超级工具箱 v2.0", url="https://wwx.lanzoux.com/iAbc1234", password="qwer", source_name="GitHub")
    merged = merge_netdisk_hits([h1, h2])
    assert len(merged) == 1
    assert merged[0].password == "qwer"
    assert merged[0].sources == ("TG", "GitHub")
    assert merged[0].admit_line() == "https://wwi.lanzoui.com/iAbc1234 提取码: qwer"

    # Store defaults + save/load + export/import roundtrip
    store = NetdiskSourceStore(tmp_path)
    defs = store.load()
    assert len(defs) == len(default_netdisk_sources())
    assert any(s.kind == "pansearch_web" and s.enabled and not s.needs_proxy for s in defs)
    assert any(s.kind == "pansou_api" and s.enabled and not s.needs_proxy for s in defs)
    assert any(s.kind == "wp_json" and s.enabled and not s.needs_proxy for s in defs)
    assert any(s.kind == "tg_web" for s in defs)
    assert any(s.kind == "github_lanzou" for s in defs)

    # Legacy schema-1 migration: auto-prepends live domestic sources and disables dead 127.0.0.1 placeholder
    legacy_dir = tmp_path / "legacy"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    (legacy_dir / "netdisk_sources.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "sources": [
                    {
                        "id": "pansou_local",
                        "name": "Local",
                        "kind": "pansou_api",
                        "endpoint": "http://127.0.0.1:8888/api/search",
                        "enabled": True,
                        "needs_proxy": False,
                    },
                    {
                        "id": "user_custom",
                        "name": "我的私有源",
                        "kind": "custom_json",
                        "endpoint": "https://my.example/api?kw={keyword}",
                        "enabled": True,
                        "needs_proxy": False,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    migrated = NetdiskSourceStore(legacy_dir).load()
    by_id = {s.id: s for s in migrated}
    assert by_id["pansearch_me"].enabled is True
    assert by_id["pansou_public"].enabled is True
    assert by_id["mpyit_wp"].enabled is True
    assert by_id["user_custom"].enabled is True
    assert by_id["pansou_local"].enabled is False

    custom = NetdiskSource(
        id="ps_custom",
        name="自建 PanSou",
        kind="pansou_api",
        endpoint="http://127.0.0.1:8888/api/search",
        enabled=True,
    )
    assert store.save([*defs, custom]) is True
    loaded = store.load()
    assert any(s.id == "ps_custom" and s.enabled for s in loaded)

    exported = NetdiskSourceStore.export_json(loaded)
    reimported = NetdiskSourceStore.import_json(exported)
    assert len(reimported) == len(loaded)


def test_pansou_tg_github_adapters_and_validity_check():
    ps_src = NetdiskSource(id="ps", name="PanSou", kind="pansou_api", endpoint="http://127.0.0.1:8888/api/search")
    ps_payload = {
        "code": 0,
        "message": "ok",
        "data": {
            "total": 5,
            "merged_by_type": {
                "quark": [{"url": "https://pan.quark.cn/s/abc123456789", "password": "q123", "note": "夸克 4K 资料", "datetime": "2026-11-25T10:00:00Z", "source": "tg:quark"}],
                "baidu": [{"url": "https://pan.baidu.com/s/1abcdefghijk", "password": "b456", "note": "百度网盘教程", "datetime": "2026-11-24T08:00:00Z"}],
                "aliyun": [{"url": "https://www.alipan.com/s/ali98765432", "password": "", "note": "阿里云盘文档"}],
                "uc": [{"url": "https://drive.uc.cn/s/uc1122334455", "password": "u789", "note": "UC 资料"}],
                "123": [{"url": "https://www.123pan.com/s/123abc-defgh", "password": "p123", "note": "123云盘镜像"}],
                "ctfile": [{"url": "https://url00.ctfile.com/f/12345-67890-abcdef", "password": "ct66", "note": "城通免登工具"}],
                "others": [{"url": "https://wwm.lanzn.com/iTool999", "note": "蓝奏小工具 提取码：lz88"}],
            },
        },
    }
    ps_hits = parse_pansou_response(ps_payload, ps_src)
    by_plat = {h.platform: h for h in ps_hits}
    assert set(NETDISK_PLATFORMS).issubset(by_plat.keys())
    assert by_plat["quark"].password == "q123"
    assert by_plat["pan123"].password == "p123"
    assert by_plat["lanzou"].password == "lz88"

    # TG channel HTML with multi-link per-line password scoping (no cross-contamination!)
    tg_src = NetdiskSource(id="tg", name="TG源", kind="tg_web", channels=("Quark_Movies",), needs_proxy=True)
    tg_html = """
    <div class="tgme_widget_message_wrap">
      <div class="tgme_widget_message_text">
        名称：开源课程合集<br/>
        夸克：https://pan.quark.cn/s/qq1122334455 提取码: qk11<br/>
        百度：https://pan.baidu.com/s/1bd998877665 提取码: bd22<br/>
        蓝奏：https://wwx.lanzoux.com/iApp7777 密码：lz33
      </div>
      <time datetime="2026-11-26T09:30:00+00:00"></time>
    </div>
    """
    tg_hits = parse_tg_channel_html(tg_html, "Quark_Movies", tg_src)
    tg_map = {h.platform: h for h in tg_hits}
    assert set(tg_map.keys()) == {"quark", "baidu", "lanzou"}
    assert tg_map["quark"].password == "qk11"
    assert tg_map["baidu"].password == "bd22"
    assert tg_map["lanzou"].password == "lz33"
    assert "开源课程合集" in tg_map["quark"].title

    # GitHub Lanzou adapter
    gh_src = NetdiskSource(id="gh", name="GitHub蓝奏", kind="github_lanzou", platforms=("lanzou",))
    gh_payload = {
        "items": [
            {
                "full_name": "dev/cool-tool",
                "description": "便携工具下载 https://wwa.lanzouy.com/iCool555 密码: abcd",
                "homepage": "",
                "updated_at": "2026-11-26T01:00:00Z",
            }
        ]
    }
    gh_hits = parse_github_lanzou_response(gh_payload, gh_src)
    assert len(gh_hits) == 1 and gh_hits[0].platform == "lanzou" and gh_hits[0].password == "abcd"

    # PanSearch Next.js __NEXT_DATA__ adapter (Baidu + Xunlei + trailing '#' cleanup)
    ps_web_src = NetdiskSource(id="pansearch_me", name="PanSearch", kind="pansearch_web", endpoint="https://www.pansearch.me/search")
    nd_json = {
        "props": {
            "pageProps": {
                "data": {
                    "total": 2,
                    "data": [
                        {
                            "id": 1,
                            "pan": "baidu",
                            "time": "2026-08-31T13:18:01+08:00",
                            "content": '名称：<span class="hl">蜡笔小新</span> 合集\n链接：<a href="https://pan.baidu.com/s/1abcXYZ987?pwd=58de">https://pan.baidu.com/s/1abcXYZ987?pwd=58de</a>',
                        },
                        {
                            "id": 2,
                            "pan": "xunlei",
                            "time": "2026-08-31T13:18:01+08:00",
                            "content": '名称：蜡笔小新剧场版\n链接：<a href="https://pan.xunlei.com/s/VOz5P-Te7W3YXrkDP6h3Zb31A1?pwd=gwkj#">https://pan.xunlei.com/s/VOz5P-Te7W3YXrkDP6h3Zb31A1?pwd=gwkj#</a>',
                        },
                    ],
                }
            }
        }
    }
    ps_web_html = f'<html><body><script id="__NEXT_DATA__" type="application/json">{json.dumps(nd_json)}</script></body></html>'
    ps_web_hits = parse_pansearch_html(ps_web_html, ps_web_src)
    ps_web_map = {h.platform: h for h in ps_web_hits}
    assert ps_web_map["baidu"].password == "58de"
    assert "蜡笔小新" in ps_web_map["baidu"].title
    assert ps_web_map["xunlei"].password == "gwkj" and not ps_web_map["xunlei"].url.endswith("#")

    # WordPress REST API adapter (CtFile ?p= + Quark + Xunlei)
    wp_src = NetdiskSource(id="mpyit_wp", name="殁漂遥", kind="wp_json", endpoint="https://www.mpyit.com/wp-json/wp/v2/posts")
    wp_payload = [
        {
            "id": 93,
            "date": "2026-11-03T18:03:00",
            "title": {"rendered": "PotPlayer 1.7.23172 &amp; 便携版"},
            "content": {
                "rendered": (
                    '<p><a href="https://url84.ctfile.com/f/19262484-17569910325507-bef08c?p=mpyit">城通网盘</a></p>'
                    '<p><a href="https://pan.quark.cn/s/3b49e7722194">夸克网盘</a></p>'
                )
            },
        }
    ]
    wp_hits = parse_wp_json_response(wp_payload, wp_src)
    wp_map = {h.platform: h for h in wp_hits}
    assert wp_map["ctfile"].password == "mpyit"
    assert wp_map["ctfile"].title == "PotPlayer 1.7.23172 & 便携版"
    assert "quark" in wp_map

    # Concurrent orchestrator with fake fetcher & proxy lease release
    released = []

    class _Lease:
        endpoint = "http://127.0.0.1:17890"

        def release(self):
            released.append(True)

    def _fake_fetch(url, **kwargs):
        if "8888/api/search" in url:
            return 200, json.dumps(ps_payload), url
        if "t.me/s/" in url:
            return 200, tg_html, url
        if "api.github.com" in url:
            return 200, json.dumps(gh_payload), url
        return 404, "", url

    hits, states = search_netdisk_sources(
        [ps_src, tg_src, gh_src],
        "课程",
        proxy_provider=lambda: _Lease(),
        fetcher=_fake_fetch,
    )
    assert released == [True]
    assert all(st["state"] == "ok" for st in states.values())
    assert len(hits) >= 7

    # Link validity checker (honest SPA unknown / valid for lanzou / expired / challenge / unknown)
    sample = by_plat["quark"]
    lz_sample = by_plat["lanzou"]
    assert check_netdisk_link_validity(sample, fetcher=lambda u, **kw: (200, "<html>SPA shell</html>", u)) == VALIDITY_UNKNOWN
    assert check_netdisk_link_validity(lz_sample, fetcher=lambda u, **kw: (200, "<html>正常分享页</html>", u)) == VALIDITY_VALID
    assert check_netdisk_link_validity(sample, fetcher=lambda u, **kw: (200, "<html>来晚了，该分享已失效</html>", u)) == VALIDITY_EXPIRED
    assert check_netdisk_link_validity(sample, fetcher=lambda u, **kw: (404, "not found", u)) == VALIDITY_EXPIRED
    assert check_netdisk_link_validity(sample, fetcher=lambda u, **kw: (403, "Cloudflare Turnstile", u)) == VALIDITY_CHALLENGE
    assert check_netdisk_link_validity(NetdiskHit(platform="quark", title="x", url="http://127.0.0.1/s/abc")) == VALIDITY_UNKNOWN


def test_bt_torznab_and_anime_rss_parsers():
    torznab_src = ResourceSource(
        id=source_id("Prowlarr"),
        name="Prowlarr",
        search_url="http://127.0.0.1:9696/1/api?t=search&apikey=abc&q={keyword}",
        division="__torznab__",
    )
    h_hex = "a" * 40
    h_hex2 = "b" * 40
    torznab_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0" xmlns:torznab="http://torznab.com/schemas/2015/feed">
      <channel>
        <item>
          <title>Sample Movie 2160p</title>
          <link>https://tracker.example/details/1</link>
          <pubDate>2026-11-25 12:00:00</pubDate>
          <size>4294967296</size>
          <torznab:attr name="magneturl" value="magnet:?xt=urn:btih:{h_hex}&amp;dn=Sample"/>
          <torznab:attr name="seeders" value="42"/>
        </item>
        <item>
          <title>Infohash Only Release</title>
          <link>https://tracker.example/details/2</link>
          <torznab:attr name="infohash" value="{h_hex2}"/>
          <torznab:attr name="size" value="1048576"/>
        </item>
      </channel>
    </rss>"""
    page = parse_page(torznab_src, torznab_xml, 1)
    assert not page.error
    assert len(page.hits) == 2
    assert page.hits[0].downloadable and page.hits[0].info_hash == h_hex and page.hits[0].size_bytes == 4294967296
    assert page.hits[1].downloadable and page.hits[1].info_hash == h_hex2 and page.hits[1].size_bytes == 1048576

    # Mikan RSS: extracts 40-hex infohash from .torrent enclosure URL
    mikan_src = ResourceSource(
        id=source_id("Mikan"),
        name="Mikan",
        search_url="https://mikanani.me/RSS/Search?searchstr={keyword}",
        division="__rss__",
    )
    mikan_hash = "c" * 40
    mikan_xml = f"""<?xml version="1.0" encoding="utf-8"?>
    <rss version="2.0"><channel><item>
      <title>[SubGroup] Anime EP01 [1080P]</title>
      <link>https://mikanani.me/Home/Episode/{mikan_hash}</link>
      <enclosure type="application/x-bittorrent" length="524288000" url="https://mikanani.me/Download/20261126/{mikan_hash}.torrent"/>
    </item></channel></rss>"""
    mpage = parse_page(mikan_src, mikan_xml, 1)
    assert not mpage.error and len(mpage.hits) == 1
    assert mpage.hits[0].info_hash == mikan_hash and mpage.hits[0].size_bytes == 524288000

    # Rejects unsafe DOCTYPE/ENTITY XML
    evil_xml = '<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe "boom">]><rss><channel></channel></rss>'
    epage = parse_page(torznab_src, evil_xml, 1)
    assert epage.error and "DOCTYPE" in epage.error


def test_studio_discover_netdisk_tab_omnibar_and_bt_feed_dialog(app, tmp_path, monkeypatch):
    from cozone.core import netdisk_search_adapters as nd_adapters

    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setattr(nd_adapters, "_http_fetch", lambda url, **kw: (200, "<html></html>", url))
    out = tmp_path / "downloads"
    out.mkdir(parents=True, exist_ok=True)
    tf = tasks_file()
    if tf.exists():
        tf.unlink(missing_ok=True)
    s = Settings.load()
    s.out_dir = str(out)
    s.theme = "dark"
    s.check_updates = False
    s.watch_clipboard = False
    s.minimize_to_tray = False
    s.restore_tasks = False

    w = StudioWindow(s)
    w.host.set_paused(True)
    w.show()
    _flush(app)
    try:
        # 1. OmniBar keyword popover exposes direct 6-netdisk search button
        w.omnibar.input.setText("开源教程")
        w.omnibar._emit_analyse()
        _flush(app)
        assert w.popover.isVisible()
        assert not w.popover.discover_netdisk_btn.isHidden()

        # Clicking 搜网盘资源 (6盘) switches to Discover Hub -> netdisk tab
        w.popover.discover_netdisk_btn.click()
        _flush(app)
        assert w._current_page == "discover"
        assert w.page_discover.seg.current == "netdisk"
        ndw = w.page_discover._widgets["netdisk"]
        assert isinstance(ndw, NetdiskSearchWidget)
        assert ndw.keyword.text() == "开源教程"
        ndw.cancel_search()

        # 2. Run offline mocked search + platform filter + validity check + admit download
        ps_payload = {
            "code": 0,
            "data": {
                "merged_by_type": {
                    "quark": [{"url": "https://pan.quark.cn/s/studio123456", "password": "q888", "note": "Studio夸克测试"}],
                    "lanzou": [{"url": "https://wwx.lanzoux.com/iStudio999", "password": "l999", "note": "Studio蓝奏测试"}],
                }
            },
        }
        ndw._store.save([
            NetdiskSource(id="ps_test", name="TestPanSou", kind="pansou_api", endpoint="http://127.0.0.1:8888/api/search", enabled=True)
        ])
        ndw._fetcher = lambda url, **kw: (200, json.dumps(ps_payload), url) if "8888" in url else (200, "<html>ok</html>", url)
        ndw.keyword.setText("Studio测试")
        ndw.start_search()
        for _ in range(80):
            time.sleep(0.02)
            _flush(app, 2)
            if ndw.table.rowCount() == 2:
                break
        assert ndw.table.rowCount() == 2

        # Filter to Lanzou only
        ndw._select_platform_filter("lanzou")
        assert ndw.table.rowCount() == 1
        ndw._select_platform_filter("all")
        assert ndw.table.rowCount() == 2

        # Background link validity check: login-free Lanzou ranks row 0 (有效), Quark SPA ranks row 1 (未确认)
        ndw.verify_selected_or_top()
        for _ in range(80):
            time.sleep(0.02)
            _flush(app, 2)
            if ndw.table.item(0, 5) and ndw.table.item(0, 5).text() == "有效":
                break
        assert ndw.table.item(0, 5).text() == "有效"
        assert ndw.table.item(1, 5).text() == "未确认"

        # Select both hits and click download -> queued via StudioHost.admit_text with scoped passwords
        ndw.table.selectAll()
        ndw._download_selected()
        _flush(app)
        assert w._current_page == "transfers"
        urls = {t.spec.url: t.spec for t in w.sched.tasks.values()}
        assert any("pan.quark.cn/s/studio123456" in u for u in urls)
        assert any("lanzoux.com/iStudio999" in u for u in urls)

        # 3. NetdiskSourcesDialog & _AddBtFeedDialog smoke check
        ns_dlg = NetdiskSourcesDialog(ndw._store, w)
        ns_dlg._add_preset("tg_web")
        assert len(ns_dlg._sources) == 2
        ns_dlg.close()
        ns_dlg.deleteLater()

        bt_dlg = _AddBtFeedDialog(w)
        bt_dlg._apply_preset(1)  # Mikan RSS
        src = bt_dlg.build_source()
        assert src is not None and src.division == "__rss__" and "{keyword}" in src.search_url
        bt_dlg.close()
        bt_dlg.deleteLater()

        rs_dlg = ResourceSourcesDialog((src,), w)
        assert rs_dlg.model.rowCount() == 1
        rs_dlg.close()
        rs_dlg.deleteLater()
        _flush(app)
    finally:
        w.shutdown()
        w.close()
        w.deleteLater()
        _flush(app, 6)
        qt_helpers.flush_deferred_deletes()
