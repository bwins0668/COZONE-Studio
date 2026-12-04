"""Tests for v0.63.0 Discover Hub roadmap (P0 -> P1 -> P4 -> P2 -> P3 -> P5)."""
from __future__ import annotations


from PySide6.QtWidgets import QApplication
import pytest

from cozone.core.netdisk_search_adapters import (
    parse_detail_page_html,
    parse_pansou_response,
    parse_tg_channel_html,
    parse_wp_json_response,
)
from cozone.core.netdisk_search_models import (
    NetdiskFilterOptions,
    NetdiskHit,
    NetdiskSource,
    VALIDITY_EXPIRED,
    VALIDITY_UNKNOWN,
    VALIDITY_VALID,
    extract_formats_and_category,
    filter_and_sort_netdisk_hits,
    merge_netdisk_hits,
    parse_date_timestamp,
    parse_size_bytes,
)
from cozone.core.resource_models import ResourceHit, SearchOptions
from cozone.core.resource_results import filter_hits


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def test_p0_metadata_normalization_and_bt_multidim_filtering():
    assert parse_size_bytes("1.5 GB") == int(1.5 * 1024**3)
    assert parse_size_bytes("450MB") == 450 * 1024**2
    assert parse_size_bytes(2048) == 2048
    assert parse_size_bytes("未知") is None

    fmts, cat = extract_formats_and_category("Inception.2010.2160p.HEVC.mkv [4.2 GB]")
    assert "mkv" in fmts and cat == "video"
    fmts2, cat2 = extract_formats_and_category("Python自动化办公实战.epub PDF 合集")
    assert "epub" in fmts2 and "pdf" in fmts2 and cat2 == "ebook"

    now_ts = parse_date_timestamp("2026-11-26 12:00")
    assert now_ts is not None
    yest_ts = parse_date_timestamp("昨天", now_ts=now_ts)
    assert yest_ts is not None and abs((now_ts - yest_ts) - 86400.0) < 1.0

    # Adapters extract normalized size_bytes, updated_ts, formats & category
    wp_src = NetdiskSource(id="wp1", name="WP", kind="wp_json", endpoint="https://demo.example/wp-json/wp/v2/posts")
    wp_hits = parse_wp_json_response(
        [
            {
                "id": 1,
                "date": "2026-11-20T10:30:00",
                "title": {"rendered": "PotPlayer 绿色便携版.7z"},
                "content": {"rendered": "<p>软件大小：48.5 MB</p><a href='https://wwm.lanzoum.com/iTest1'>下载</a> 密码: abcd"},
            }
        ],
        wp_src,
    )
    assert len(wp_hits) == 1
    assert wp_hits[0].size_bytes == int(48.5 * 1024 * 1024)
    assert "7z" in wp_hits[0].formats and wp_hits[0].category == "software"
    assert wp_hits[0].updated_ts is not None

    ps_src = NetdiskSource(id="ps1", name="PS", kind="pansou_api", endpoint="https://ps.example/api/search")
    ps_hits = parse_pansou_response(
        {
            "merged_by_type": {
                "quark": [
                    {"url": "https://pan.quark.cn/s/abc123", "note": "4K 纪录片 2160p.mkv (12.5 GB)", "datetime": "2026-11-22T08:00:00Z"},
                ]
            }
        },
        ps_src,
    )
    assert len(ps_hits) == 1 and ps_hits[0].size_bytes == int(12.5 * 1024**3)
    assert "mkv" in ps_hits[0].formats

    tg_hits = parse_tg_channel_html(
        '<div class="tgme_widget_message_wrap"><div class="tgme_widget_message"><div class="tgme_widget_message_text">'
        '沙丘2.Dune.Part.Two.mp4<br>大小：3.2 GB<br>'
        '<a href="https://pan.xunlei.com/s/VN123abc?pwd=xy12">迅雷</a>'
        '</div><time datetime="2026-11-25T15:00:00+00:00"></time></div></div>',
        "demo",
        NetdiskSource(id="tg", name="TG", kind="tg_web", channels=("demo",)),
    )
    assert len(tg_hits) == 1 and tg_hits[0].password == "xy12" and tg_hits[0].size_bytes == int(3.2 * 1024**3)

    det_hits = parse_detail_page_html(
        '<html><head><meta property="article:published_time" content="2026-11-24T09:00:00"></head>'
        '<body><h1>DeepSeek Guide.pdf</h1><div>文件大小：18 MB</div>'
        '<a href="https://url84.ctfile.com/f/123-456?p=8888">CT</a></body></html>',
        NetdiskSource(id="det", name="DET", kind="html_detail_web", endpoint="https://det.example/?s={keyword}"),
    )
    assert len(det_hits) == 1 and det_hits[0].date_text.startswith("2026-11-24") and "pdf" in det_hits[0].formats

    # Netdisk multi-dim filter & numeric size sort (not alphabetical "200 MB" > "1.5 GB")
    h_small = NetdiskHit(platform="lanzou", title="App.apk", url="https://wwa.lanzoum.com/i1", size_text="200 MB", date_text="2026-11-25", validity=VALIDITY_VALID)
    h_big = NetdiskHit(platform="quark", title="Movie.mkv", url="https://pan.quark.cn/s/m1", size_text="1.5 GB", date_text="2026-11-01", validity=VALIDITY_EXPIRED)
    h_doc = NetdiskHit(platform="ctfile", title="Manual.pdf", url="https://url84.ctfile.com/f/1", size_text="15 MB", date_text="2025-01-01", validity=VALIDITY_UNKNOWN)
    merged = merge_netdisk_hits([h_small, h_big, h_doc])
    sorted_by_size = filter_and_sort_netdisk_hits(merged, NetdiskFilterOptions(sort_by="size", descending=True))
    assert [h.size_text for h in sorted_by_size] == ["1.5 GB", "200 MB", "15 MB"]

    recent_docs_hidden_dead = filter_and_sort_netdisk_hits(
        merged,
        NetdiskFilterOptions(hide_expired=True, max_age_days=30, include_unknown_date=False, now_ts=now_ts),
    )
    assert [h.url for h in recent_docs_hidden_dead] == ["https://wwa.lanzoum.com/i1"]

    # BT ResourceHit multi-dim filtering (maximum_size, date window, formats)
    bt_hits = (
        ResourceHit("s1", "Demo Movie 1080p.mkv", "magnet:?xt=urn:btih:" + "a" * 40, size_bytes=2 * 1024**3, date_text="2026-11-20"),
        ResourceHit("s1", "Huge 4K Remux.mkv", "magnet:?xt=urn:btih:" + "b" * 40, size_bytes=20 * 1024**3, date_text="2026-11-21"),
        ResourceHit("s1", "Old Book Pack.epub", "magnet:?xt=urn:btih:" + "c" * 40, size_bytes=500 * 1024**2, date_text="2024-05-01"),
    )
    bt_filtered = filter_hits(
        bt_hits,
        "",
        SearchOptions(
            minimum_size=1024**3,
            maximum_size=5 * 1024**3,
            include_unknown_size=False,
            date_after="2026-01-01",
            formats=("mkv",),
        ),
    )
    assert len(bt_filtered) == 1 and bt_filtered[0].title == "Demo Movie 1080p.mkv"


def test_p0_netdisk_widget_numeric_sort_and_dim_filters(app, tmp_path):
    from cozone.core.netdisk_search_store import NetdiskSourceStore
    from cozone.gui.studio.netdisk_search_widget import NetdiskSearchWidget

    w = NetdiskSearchWidget(store=NetdiskSourceStore(tmp_path), embedded_in_discover=True)
    try:
        assert w.table.columnCount() == 9
        w._all_hits = [
            NetdiskHit(platform="lanzou", title="Tool.exe", url="https://wwa.lanzoum.com/iA", size_text="200 MB", date_text="2026-11-25"),
            NetdiskHit(platform="quark", title="Film.mkv", url="https://pan.quark.cn/s/B", size_text="1.5 GB", date_text="2026-10-01"),
            NetdiskHit(platform="ctfile", title="Guide.pdf", url="https://url84.ctfile.com/f/C", size_text="12 MB", date_text="2026-11-24"),
        ]
        w._render_table()
        # Click column 6 (大小) -> defaults to descending numeric byte order (1.5 GB > 200 MB > 12 MB)
        w._on_header_clicked(6)
        assert w.table.item(0, 6).text() == "1.5 GB"
        assert w.table.item(1, 6).text() == "200 MB"
        assert w.table.item(2, 6).text() == "12 MB"

        # Filter by format = ebook -> only Guide.pdf remains
        idx = w.format_combo.findData("ebook")
        w.format_combo.setCurrentIndex(idx)
        assert w.table.rowCount() == 1
        assert "Guide.pdf" in w.table.item(0, 1).text()

        w._reset_dim_filters()
        assert w.table.rowCount() == 3
    finally:
        w.shutdown()
        w.deleteLater()
        QApplication.processEvents()


def test_p1_share_probe_engines_cache_and_auto_exclude(app, tmp_path):
    from cozone.core.netdisk_search_adapters import check_netdisk_link_validity
    from cozone.core.netdisk_search_models import VALIDITY_CHALLENGE
    from cozone.core.netdisk_search_store import NetdiskSourceStore
    from cozone.core.share_probe import ShareProbeCache, probe_netdisk_hit
    from cozone.engines.netdisk import NetdiskFile, NetdiskSession, NetdiskVerifyRequired, PermanentError
    from cozone.gui.studio.netdisk_search_widget import NetdiskSearchWidget

    cache = ShareProbeCache(tmp_path)

    # 1. Cancelled Baidu share pattern ("来晚啦，该分享已被取消") -> EXPIRED
    dead_bd = NetdiskHit(platform="baidu", title="DeadShare", url="https://pan.baidu.com/s/1DeadDemo?pwd=abcd")
    assert check_netdisk_link_validity(dead_bd, fetcher=lambda u, **kw: (200, "<html>来晚啦，该分享已被取消</html>", u)) == VALIDITY_EXPIRED

    # 2. Fake resolver factory testing all outcomes without real network:
    class _AliveResolver:
        def open_session(self, url, pwd=""):
            return NetdiskSession(platform="quark", share_id="q1", title="LiveMovieFolder", pwd=pwd)

        def list(self, session, dir_id=""):
            return [
                NetdiskFile(fid="f1", name="FeatureFilm.mkv", size=2 * 1024**3, is_dir=False),
                NetdiskFile(fid="f2", name="Subtitles.ass", size=128 * 1024, is_dir=False),
            ]

    class _DeadResolver:
        def open_session(self, url, pwd=""):
            raise PermanentError("分享已被取消或不存在")

    class _CaptchaResolver:
        def open_session(self, url, pwd=""):
            raise NetdiskVerifyRequired("触发滑块人机验证")

    alive_hit = NetdiskHit(platform="quark", title="Unknown", url="https://pan.quark.cn/s/qAlive1")
    r_alive = probe_netdisk_hit(
        alive_hit,
        cache=cache,
        resolver_factory=lambda plat, url, http: _AliveResolver(),
    )
    assert r_alive.validity == VALIDITY_VALID
    assert r_alive.size_bytes == 2 * 1024**3 + 128 * 1024
    assert "mkv" in r_alive.formats

    # Cached hit returns from_cache=True
    r_cached = probe_netdisk_hit(alive_hit, cache=cache)
    assert r_cached.from_cache is True and r_cached.validity == VALIDITY_VALID

    dead_quark = NetdiskHit(platform="quark", title="Dead", url="https://pan.quark.cn/s/qDead1")
    r_dead = probe_netdisk_hit(dead_quark, cache=cache, resolver_factory=lambda plat, url, http: _DeadResolver())
    assert r_dead.validity == VALIDITY_EXPIRED

    cap_hit = NetdiskHit(platform="xunlei", title="Cap", url="https://pan.xunlei.com/s/xCap1")
    r_cap = probe_netdisk_hit(cap_hit, cache=cache, resolver_factory=lambda plat, url, http: _CaptchaResolver())
    assert r_cap.validity == VALIDITY_CHALLENGE

    # 3. Widget default mode hides EXPIRED rows & surfaces audit bar
    w = NetdiskSearchWidget(store=NetdiskSourceStore(tmp_path), embedded_in_discover=True)
    try:
        w._all_hits = [r_alive.apply_to_hit(alive_hit), r_dead.apply_to_hit(dead_quark)]
        w._render_table()
        assert w.table.rowCount() == 1
        assert w.table.item(0, 1).text() == "LiveMovieFolder"
        assert "已自动排除 1 条" in w._expired_lbl.text()
        assert not w._expired_bar.isHidden()

        # Switch to "all" -> both appear
        w.validity_combo.setCurrentIndex(w.validity_combo.findData("all"))
        assert w.table.rowCount() == 2
    finally:
        w.shutdown()
        w.deleteLater()
        QApplication.processEvents()


def test_p4_self_healing_passwords_ads_charset_and_source_scores(tmp_path):
    from cozone.core.netdisk_search_adapters import (
        _clean_share_url,
        decode_html_bytes,
        heal_redirected_endpoint,
    )
    from cozone.core.netdisk_search_models import canonical_netdisk_key, rank_netdisk_hits
    from cozone.core.netdisk_source_health import NetdiskSourceHealth, select_fallback_mirror
    from cozone.core.share_probe import probe_netdisk_hit
    from cozone.engines.netdisk import NetdiskFile, NetdiskPasswordRequired, NetdiskSession

    # 1. URL canonicalization & domain alias deduplication
    assert _clean_share_url("http://pan.baidu.com/s/1Test123&amp;") == "https://pan.baidu.com/s/1Test123&" or _clean_share_url("http://pan.baidu.com/s/1Test123#】") == "https://pan.baidu.com/s/1Test123"
    assert canonical_netdisk_key("aliyun", "https://www.aliyundrive.com/s/Demo99") == canonical_netdisk_key("aliyun", "https://www.alipan.com/s/Demo99")
    assert _clean_share_url("https://example.com/qr.png") == ""

    # 2. GBK/GB2312 HTML decoding avoids ISO-8859-1 mojibake
    gbk_html = '<html><head><meta charset="gb2312"></head><body><h1>中文软件下载测试</h1></body></html>'.encode("gb18030")
    assert "中文软件下载测试" in decode_html_bytes(gbk_html, "text/html", "ISO-8859-1")

    # 3. 301/308 host migration rewrite preserves template
    healed = heal_redirected_endpoint("http://old.example/?s={keyword}", "http://old.example/?s=demo", "https://new.example/?s=demo")
    assert healed == "https://new.example/?s={keyword}"

    # 4. Multi-candidate password backtracking (OCR 0/O self-healing) & backfill
    class _PwdRetryResolver:
        def open_session(self, url, pwd=""):
            if pwd == "a0bc":
                return NetdiskSession(platform="quark", share_id="p1", title="RealArchive", pwd=pwd)
            raise NetdiskPasswordRequired("提取码错误")

        def list(self, session, dir_id=""):
            return [NetdiskFile(fid="1", name="Software.zip", size=50 * 1024 * 1024, is_dir=False)]

    wrong_pwd_hit = NetdiskHit(platform="quark", title="App", url="https://pan.quark.cn/s/p1", password="aObc")
    res = probe_netdisk_hit(wrong_pwd_hit, resolver_factory=lambda *a: _PwdRetryResolver())
    assert res.validity == VALIDITY_VALID
    assert res.password == "a0bc"
    healed_hit = res.apply_to_hit(wrong_pwd_hit)
    assert healed_hit.password == "a0bc"
    assert "纠偏提取码" in healed_hit.validity_reason

    # 5. Tiny ad-shell detection -> L4
    class _AdResolver:
        def open_session(self, url, pwd=""):
            return NetdiskSession(platform="quark", share_id="ad1", title="AdShare", pwd=pwd)

        def list(self, session, dir_id=""):
            return [
                NetdiskFile(fid="1", name="加群防走丢扫码.png", size=4200, is_dir=False),
                NetdiskFile(fid="2", name="先看这里获取密码.txt", size=512, is_dir=False),
            ]

    ad_hit = NetdiskHit(platform="quark", title="Demo", url="https://pan.quark.cn/s/ad1")
    ad_res = probe_netdisk_hit(ad_hit, resolver_factory=lambda *a: _AdResolver())
    assert ad_res.suspected_ad is True
    assert ad_res.apply_to_hit(ad_hit).availability_tier == "L4"

    # 6. Source health dead-rate downranking + mirror fallback selection
    health = NetdiskSourceHealth(tmp_path)
    health.record_ok("clean_src", 120)
    health.record_ok("spam_src", 120)
    health.record_probe_results(
        [NetdiskHit(platform="quark", title=f"C{i}", url=f"https://pan.quark.cn/s/c{i}", source_id="clean_src", validity=VALIDITY_VALID) for i in range(4)]
        + [NetdiskHit(platform="quark", title=f"S{i}", url=f"https://pan.quark.cn/s/s{i}", source_id="spam_src", validity=VALIDITY_EXPIRED) for i in range(4)]
    )
    scores = health.source_scores()
    assert scores["clean_src"] > scores["spam_src"]
    h_spam = NetdiskHit(platform="quark", title="SameTool", url="https://pan.quark.cn/s/sp", source_id="spam_src", source_name="Spam")
    h_clean = NetdiskHit(platform="quark", title="SameTool", url="https://pan.quark.cn/s/cl", source_id="clean_src", source_name="Clean")
    ranked = rank_netdisk_hits([h_spam, h_clean], source_scores=scores)
    assert ranked[0].source_id == "clean_src"

    dead_mirror = NetdiskHit(platform="baidu", title="SameTool", url="https://pan.baidu.com/s/dead", validity=VALIDITY_EXPIRED)
    fallback = select_fallback_mirror(dead_mirror, [dead_mirror, h_clean])
    assert fallback is not None and fallback.key == h_clean.key


def test_p2_rss_discourse_pansou_failover_and_schema4_migration(tmp_path):
    import json
    from cozone.core.netdisk_search_adapters import (
        parse_discourse_response,
        parse_rss_atom_response,
        search_netdisk_sources,
    )
    from cozone.core.netdisk_search_store import STORE_SCHEMA, NetdiskSourceStore

    # 1. RSS 2.0 XML adapter with scoped password & size extraction
    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0">
      <channel>
        <item>
          <title>Blender 4.3 便携包.7z</title>
          <pubDate>Tue, 25 Nov 2026 10:00:00 +0800</pubDate>
          <description><![CDATA[文件大小：320 MB 下载：<a href="https://pan.quark.cn/s/bl43demo">夸克</a> 提取码: 9876]]></description>
        </item>
      </channel>
    </rss>"""
    rss_src = NetdiskSource(id="r1", name="RSS", kind="rss_atom_web", endpoint="https://blog.example/?s={keyword}&feed=rss2")
    rss_hits = parse_rss_atom_response(rss_xml, rss_src)
    assert len(rss_hits) == 1
    assert rss_hits[0].platform == "quark" and rss_hits[0].password == "9876"
    assert rss_hits[0].size_bytes == 320 * 1024 * 1024

    # 2. Discourse /search.json adapter
    disc_src = NetdiskSource(id="d1", name="Forum", kind="discourse_api", endpoint="https://forum.example/search.json?q={keyword}")
    disc_payload = {
        "topics": [{"id": 77, "title": "OmniGrab 插件合集.pdf", "last_posted_at": "2026-11-24T08:00:00Z"}],
        "posts": [{"topic_id": 77, "created_at": "2026-11-24T08:00:00Z", "blurb": "蓝奏分流 https://wwa.lanzoum.com/iDisc77 密码: ab12 文件大小: 24 MB"}],
    }
    disc_hits = parse_discourse_response(disc_payload, disc_src)
    assert len(disc_hits) == 1
    assert disc_hits[0].platform == "lanzou" and disc_hits[0].password == "ab12" and "pdf" in disc_hits[0].formats

    # 3. Multi-node PanSou endpoint failover (primary 502 -> secondary succeeds)
    ps_failover = NetdiskSource(
        id="ps_multi",
        name="PanSou Multi",
        kind="pansou_api",
        endpoint="https://node1.example/api/search,https://node2.example/api/search",
    )

    def _fake_multi(url, **kw):
        if "node1.example" in url:
            return 502, "Bad Gateway", url
        return 200, json.dumps({"data": {"merged_by_type": {"lanzou": [{"url": "https://wwm.lanzn.com/iNode2", "note": "Failover OK"}]}}}), url

    hits, states = search_netdisk_sources([ps_failover], "demo", fetcher=_fake_multi)
    assert states["ps_multi"]["state"] == "ok" and len(hits) == 1

    # 4. Schema 3 -> 4 migration injects iplaysoft_rss & discourse_custom while preserving user entries
    p = tmp_path / "netdisk_sources.json"
    p.write_text(json.dumps({"schema": 3, "sources": [{"id": "pansearch_me", "name": "PS", "kind": "pansearch_web", "endpoint": "https://www.pansearch.me/search"}]}), encoding="utf-8")
    store = NetdiskSourceStore(tmp_path)
    migrated = store.load()
    m_ids = {s.id for s in migrated}
    assert {"pansearch_me", "iplaysoft_rss", "discourse_custom"}.issubset(m_ids)
    assert json.loads(p.read_text(encoding="utf-8"))["schema"] == STORE_SCHEMA


def test_p3_tier_grading_and_baidu_zero_quota_demotion(app, tmp_path):
    from cozone.core.netdisk_search_models import (
        LocalNetdiskCapability,
        apply_availability_tiers,
        rank_netdisk_hits,
    )
    from cozone.core.netdisk_search_store import NetdiskSourceStore
    from cozone.gui.studio.netdisk_search_widget import NetdiskSearchWidget

    cap_full_bd = LocalNetdiskCapability(logged_in_platforms=frozenset({"baidu"}), baidu_free_bytes=0)
    h_baidu_big = NetdiskHit(platform="baidu", title="BigPack.iso", url="https://pan.baidu.com/s/1Big", size_text="1.2 GB", validity=VALIDITY_VALID)
    h_quark_big = NetdiskHit(platform="quark", title="BigPack.iso", url="https://pan.quark.cn/s/qBig", size_text="1.2 GB", validity=VALIDITY_VALID)
    h_lanzou = NetdiskHit(platform="lanzou", title="Small.exe", url="https://wwa.lanzoum.com/iSml", size_text="20 MB", validity=VALIDITY_VALID)

    tiered = apply_availability_tiers([h_baidu_big, h_quark_big, h_lanzou], cap_full_bd)
    assert tiered[0].availability_tier == "L2" and "剩余仅 0 MB" in tiered[0].validity_reason
    assert tiered[2].availability_tier == "L1"

    # Even with same validity=VALID, when Baidu has 0 MB free cloud quota, login-free/viable platforms outrank it
    ranked = rank_netdisk_hits([h_baidu_big, h_quark_big, h_lanzou], capability=cap_full_bd)
    assert ranked[0].platform == "lanzou"
    assert ranked[-1].platform == "baidu"

    w = NetdiskSearchWidget(
        store=NetdiskSourceStore(tmp_path),
        capability_provider=lambda: cap_full_bd,
        embedded_in_discover=True,
    )
    try:
        w._all_hits = list(tiered)
        w._render_table()
        assert w.table.columnCount() == 9
        assert "L1" in w.table.item(2, 8).text()
        w.ready_only_btn.setChecked(True)
        assert w.table.rowCount() == 1
        assert w.table.item(0, 1).text() == "Small.exe"
    finally:
        w.shutdown()
        w.deleteLater()
        QApplication.processEvents()


def test_p5_keyword_watch_filters_and_excludes_dead_shares(tmp_path):
    import json
    from cozone.core.keyword_watch import KeywordWatchStore, check_keyword_watch

    kw_store = KeywordWatchStore(tmp_path)
    watch, created = kw_store.add_keyword(
        "PotPlayer",
        format_filter="software",
        exclude_expired=True,
        require_alive=True,
    )
    assert created

    src = NetdiskSource(id="ps1", name="PS", kind="pansou_api", endpoint="https://ps.example/api/search")
    payload = {
        "data": {
            "merged_by_type": {
                "lanzou": [
                    {"url": "https://wwa.lanzoum.com/iLiveApp", "note": "PotPlayer 绿色便携版.exe (40 MB)"},
                    {"url": "https://wwa.lanzoum.com/iDeadApp", "note": "PotPlayer 旧版安装包.exe"},
                ],
                "quark": [
                    {"url": "https://pan.quark.cn/s/qMovie1", "note": "PotPlayer 教程视频.mp4"},
                ],
            }
        }
    }

    def _fake_probe(hit: NetdiskHit):
        return VALIDITY_EXPIRED if "DeadApp" in hit.url else VALIDITY_VALID

    updated, added_n = check_keyword_watch(
        watch,
        [src],
        fetcher=lambda u, **kw: (200, json.dumps(payload), u),
        probe_fn=_fake_probe,
    )
    assert added_n == 1
    assert len(updated.new_hits) == 1
    assert updated.new_hits[0]["url"] == "https://wwa.lanzoum.com/iLiveApp"
    # Both dead & live keys recorded in seen_keys so dead link is never alerted again
    assert any("DeadApp" in k for k in updated.seen_keys)
