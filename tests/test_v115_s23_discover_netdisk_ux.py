"""v1.1.5 S23 tests: WCAG dedup, Netdisk quick-filter pills, passcode auto-copy, URL/title dedup, and Discover margins/QSS/tooltips."""
from __future__ import annotations

import ast
import json
from pathlib import Path
import re
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication

from cozone.core.netdisk_search_models import (
    VALIDITY_EXPIRED,
    VALIDITY_UNKNOWN,
    VALIDITY_VALID,
    NetdiskHit,
    NetdiskSource,
)
from cozone.core.netdisk_search_store import NetdiskSourceStore, default_netdisk_sources
from cozone.gui.studio import discover_admission as DA
from cozone.gui.studio import netdisk_search_widget as NSW
from cozone.gui.studio import netdisk_sources_dialog as NSD
from cozone.gui.studio import theme as STUDIO_THEME_MOD
from cozone.gui.studio.netdisk_search_widget import (
    QUICK_PROVIDER_PILLS,
    NetdiskSearchWidget,
    deduplicate_netdisk_hits,
    normalize_netdisk_title,
    normalize_netdisk_url,
)
from cozone.gui.studio.page_discover import DiscoverHubPage
from cozone.gui.studio.theme import STUDIO_THEMES, resolved_tokens, studio_theme
from tests import qt_helpers


@pytest.fixture
def app(request):
    return qt_helpers.qapp(request)


def _flush(qapp: QApplication, ticks: int = 4) -> None:
    for _ in range(ticks):
        qapp.processEvents()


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
        sched=SimpleNamespace(admit=lambda *_a, **_kw: SimpleNamespace(created=True, task_id="t_s23")),
        proxy_manager=lambda: SimpleNamespace(acquire=lambda: None),
        admit_text=lambda *_a, **_kw: (1, 0, []),
    )


# ====================================================================== 1. WCAG Deduplication & Aliases
def test_wcag_helpers_deduplicated_with_aliases_and_safe_delegation(app, monkeypatch) -> None:
    # Module-level aliases preserved across both discover_admission & netdisk_sources_dialog
    assert DA._srgb_luminance is DA._relative_luminance
    assert DA._wcag_contrast is DA.wcag_contrast_ratio
    assert NSD._relative_luminance is DA._relative_luminance
    assert NSD._srgb_luminance is DA._srgb_luminance
    assert NSD._wcag_contrast is DA._wcag_contrast
    assert NSD._ensure_wcag_fg is DA._ensure_wcag_fg
    assert NSD._theme_table_bg_hexes is DA._theme_table_bg_hexes

    # Static AST verification: netdisk_sources_dialog.py has zero duplicate local defs of WCAG helpers
    nsd_path = Path(NSD.__file__).resolve()
    tree = ast.parse(nsd_path.read_text(encoding="utf-8"))
    local_defs = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
    for forbidden_dup in ("_relative_luminance", "_srgb_luminance", "_wcag_contrast", "_ensure_wcag_fg"):
        assert forbidden_dup not in local_defs, f"{forbidden_dup} must be imported, not duplicated in netdisk_sources_dialog.py"

    # Fallback path works identically for hex strings and QColor across all 4 themes
    orig_theme = studio_theme.name
    try:
        for th in STUDIO_THEMES:
            studio_theme.apply(th, app=app)
            toks = resolved_tokens(th, studio_theme.accent_key)
            bg = toks["surface"]
            fg_str = DA.ensure_wcag_foreground(toks["disabled"], bg, min_ratio=4.5)
            assert DA.wcag_contrast_ratio(fg_str, bg) >= 4.5
            fg_col = NSD._ensure_wcag_fg(toks["disabled"], (toks["surface"], toks["card"], toks["card2"]))
            assert isinstance(fg_col, QColor)
            assert NSD._wcag_contrast(fg_col, QColor(bg)) >= 4.5
            assert abs(DA._relative_luminance(bg) - NSD._srgb_luminance(QColor(bg))) < 1e-6

        # Delegation path when theme.py exposes canonical WCAG functions
        calls: list[str] = []

        def _fake_lum(color):
            calls.append("lum")
            c = QColor(color) if isinstance(color, str) else color
            return 0.2126 * (c.red() / 255.0) + 0.7152 * (c.green() / 255.0) + 0.0722 * (c.blue() / 255.0)

        def _fake_ratio(fg, bg):
            calls.append("ratio")
            l1, l2 = _fake_lum(fg), _fake_lum(bg)
            return (max(l1, l2) + 0.05) / (min(l1, l2) + 0.05)

        def _fake_ensure(fg, backgrounds, *, min_ratio=4.5, fallback_hex=None):
            calls.append("ensure")
            target = fallback_hex or studio_theme.token("text")
            return QColor(target) if isinstance(fg, QColor) else target

        monkeypatch.setattr(STUDIO_THEME_MOD, "relative_luminance", _fake_lum, raising=False)
        monkeypatch.setattr(STUDIO_THEME_MOD, "wcag_contrast_ratio", _fake_ratio, raising=False)
        monkeypatch.setattr(STUDIO_THEME_MOD, "ensure_wcag_contrast", _fake_ensure, raising=False)

        studio_theme.apply("obsidian", app=app)
        toks = resolved_tokens("obsidian", studio_theme.accent_key)
        _ = DA._relative_luminance(toks["text"])
        _ = NSD._wcag_contrast(QColor(toks["text"]), QColor(toks["bg"]))
        res_col = NSD._ensure_wcag_fg(toks["bg"], (toks["surface"], toks["card"]))
        res_hex = DA.ensure_wcag_foreground(toks["bg"], toks["surface"])
        assert "lum" in calls and "ratio" in calls and "ensure" in calls
        assert isinstance(res_col, QColor) and res_col.isValid()
        assert isinstance(res_hex, str) and res_hex.startswith("#")
    finally:
        studio_theme.apply(orig_theme, app=app)


# ====================================================================== 2. Provider Quick-Filter Pills & O(N) Filtering
def test_provider_quick_filter_pills_live_counts_and_on_filtering(app, tmp_path: Path) -> None:
    store = NetdiskSourceStore(tmp_path)
    w = NetdiskSearchWidget(store=store, embedded_in_discover=True)
    try:
        # Exact 6 quick-filter pills in required order
        assert tuple(w.quick_provider_buttons.keys()) == ("all", "quark", "aliyun", "baidu", "xunlei", "uc")
        assert tuple((k, w.quick_provider_buttons[k].text()) for k in w.quick_provider_buttons) == QUICK_PROVIDER_PILLS
        assert w.quick_provider_buttons["all"].isChecked() is True

        hits = [
            NetdiskHit(platform="quark", title="星际穿越 4K 夸克1", url="https://pan.quark.cn/s/q1", password="q111", source_name="S1"),
            NetdiskHit(platform="quark", title="星际穿越 1080p 夸克2", url="https://pan.quark.cn/s/q2", password="q222", source_name="S2"),
            NetdiskHit(platform="aliyun", title="星际穿越 4K 阿里", url="https://www.alipan.com/s/a1", password="a111", source_name="S1"),
            NetdiskHit(platform="baidu", title="星际穿越 4K 百度", url="https://pan.baidu.com/s/1b1", password="b111", source_name="S2"),
            NetdiskHit(platform="xunlei", title="星际穿越 4K 迅雷", url="https://pan.xunlei.com/s/x1", password="x111", source_name="S3"),
            NetdiskHit(platform="uc", title="星际穿越 4K UC", url="https://drive.uc.cn/s/u1", password="u111", source_name="S3"),
            NetdiskHit(platform="lanzou", title="星际穿越 字幕包", url="https://wwa.lanzoum.com/iL1", password="l111", source_name="S4"),
        ]
        updated_counts: list[int] = []
        w.results_updated.connect(updated_counts.append)
        w.set_hits(hits)

        assert w.table.rowCount() == 7
        assert w.quick_provider_buttons["all"].text() == "全部 (7)"
        assert w.quick_provider_buttons["quark"].text() == "夸克 (2)"
        assert w.quick_provider_buttons["aliyun"].text() == "阿里 (1)"
        assert w.quick_provider_buttons["baidu"].text() == "百度 (1)"
        assert w.quick_provider_buttons["xunlei"].text() == "迅雷 (1)"
        assert w.quick_provider_buttons["uc"].text() == "UC (1)"
        assert w._plat_buttons["lanzou"].text() == "蓝奏云 (1)"
        assert w.provider_hit_counts()["all"] == 7

        # Click each quick-filter pill and verify exact displayed subset
        for key, expected_n in (("quark", 2), ("aliyun", 1), ("baidu", 1), ("xunlei", 1), ("uc", 1), ("all", 7)):
            w.quick_provider_buttons[key].click()
            assert w.table.rowCount() == expected_n
            assert w.quick_provider_buttons[key].isChecked() is True
            if key != "all":
                for row in range(w.table.rowCount()):
                    hit = w.table.item(row, 0).data(Qt.UserRole)
                    assert hit.platform == key
        assert updated_counts[-1] == 7

        # O(N) performance check with 5,000 hits across all 5 core providers
        big_plats = ("quark", "aliyun", "baidu", "xunlei", "uc")
        big_hits = [
            NetdiskHit(
                platform=big_plats[i % 5],
                title=f"Large Dataset Item {i}",
                url=f"https://pan.quark.cn/s/big{i:06d}" if i % 5 == 0 else f"https://example.org/{big_plats[i % 5]}/{i:06d}",
                password="p123",
                source_name="bench",
            )
            for i in range(5_000)
        ]
        w._all_hits = big_hits
        t0 = time.perf_counter()
        w._render_table()
        w.quick_provider_buttons["quark"].click()
        w.quick_provider_buttons["uc"].click()
        w.quick_provider_buttons["all"].click()
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert w.table.rowCount() == 5_000
        assert w.quick_provider_buttons["quark"].text() == "夸克 (1000)"
        assert w.quick_provider_buttons["uc"].text() == "UC (1000)"
        assert elapsed_ms < 800.0, f"Quick-filter pill cycle on 5k hits took {elapsed_ms:.1f}ms"
    finally:
        w.shutdown()
        w.close()
        w.deleteLater()
        _flush(app)


# ====================================================================== 3. Auto-Copy Passcode on Open
def test_opening_share_link_auto_copies_passcode_and_emits_confirmation(app, tmp_path: Path) -> None:
    store = NetdiskSourceStore(tmp_path)
    w = NetdiskSearchWidget(store=store, embedded_in_discover=True)
    host = _make_stub_host(tmp_path)
    page = DiscoverHubPage(host)
    try:
        msgs: list[str] = []
        sniff_code: list[tuple[str, str]] = []
        sniff_url: list[str] = []
        w.status_message.connect(msgs.append)
        w.open_in_sniff_with_code.connect(lambda u, p: sniff_code.append((u, p)))
        w.open_in_sniff_requested.connect(sniff_url.append)

        # 1. Explicit password field
        hit_explicit = NetdiskHit(
            platform="quark",
            title="纪录片合集",
            url="https://pan.quark.cn/s/openA1#/list/share",
            password="q8x9",
            source_name="S1",
        )
        # 2. Hash-embedded 提取码 without explicit password field
        hit_embedded = NetdiskHit(
            platform="baidu",
            title="工具箱",
            url="https://pan.baidu.com/s/1openB2#提取码:bd77",
            password="",
            source_name="S2",
        )
        # 3. Passwordless share link must not clobber clipboard or emit passcode confirmation
        hit_plain = NetdiskHit(
            platform="aliyun",
            title="公开镜像",
            url="https://www.alipan.com/s/openC3",
            password="",
            source_name="S3",
        )
        w.set_hits([hit_explicit, hit_embedded, hit_plain])

        # Open explicit-password hit via _open_selected_in_sniff
        row_explicit = next(r for r in range(w.table.rowCount()) if "纪录片合集" in w.table.item(r, 1).text())
        w.table.clearSelection()
        w.table.selectRow(row_explicit)
        w._open_selected_in_sniff()
        assert QApplication.clipboard().text() == "q8x9"
        assert msgs[-1] == "已复制提取码 q8x9"
        assert w.status_lbl.text() == "已复制提取码 q8x9"
        assert sniff_code[-1] == ("https://pan.quark.cn/s/openA1?pwd=q8x9#/list/share", "q8x9")
        assert sniff_url[-1] == "https://pan.quark.cn/s/openA1?pwd=q8x9#/list/share"

        # Open hash-embedded passcode hit via open_share_link
        w.open_share_link(hit_embedded)
        assert QApplication.clipboard().text() == "bd77"
        assert msgs[-1] == "已复制提取码 bd77"
        assert sniff_code[-1] == ("https://pan.baidu.com/s/1openB2?pwd=bd77", "bd77")

        # Open passwordless hit preserves previous clipboard and emits no passcode confirmation
        QApplication.clipboard().setText("KEEP_USER_CLIPBOARD")
        prev_msg_count = len(msgs)
        w.open_share_link(hit_plain)
        assert QApplication.clipboard().text() == "KEEP_USER_CLIPBOARD"
        assert len(msgs) == prev_msg_count

        # DiscoverHubPage mirror drawer workshop open also copies passcode & emits toast
        page_sniff: list[tuple[str, str]] = []
        page.open_in_sniff_with_code.connect(lambda u, p: page_sniff.append((u, p)))
        page._open_netdisk_hit_in_workshop(
            NetdiskHit(platform="xunlei", title="蓝光原盘", url="https://pan.xunlei.com/s/xl99#提取码:xl56")
        )
        assert QApplication.clipboard().text() == "xl56"
        assert host.toasts[-1] == "已复制提取码 xl56"
        assert page_sniff[-1] == ("https://pan.xunlei.com/s/xl99?pwd=xl56", "xl56")
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        w.shutdown()
        w.close()
        w.deleteLater()
        _flush(app)


# ====================================================================== 4. URL/Title Deduplication (Sources Intact!)
def test_deduplicate_normalized_url_and_title_pairs_preserves_all_sources(app, tmp_path: Path) -> None:
    # Normalized URL equivalences
    assert normalize_netdisk_url("http://www.aliyundrive.com/s/AbC123/?from=blog", "aliyun") == normalize_netdisk_url(
        "https://alipan.com/s/AbC123#提取码:aa11", "aliyun"
    )
    assert normalize_netdisk_url("https://pan.baidu.com/share/init?surl=XyZ999&pwd=bb22", "baidu") == normalize_netdisk_url(
        "https://pan.baidu.com/s/1XyZ999?utm_source=test", "baidu"
    )
    assert normalize_netdisk_url("https://pan.quark.cn/s/qk88?from=a", "quark") == normalize_netdisk_url(
        "https://pan.quark.cn/s/qk88#/list/share?pwd=qk88", "quark"
    )
    assert normalize_netdisk_title("【夸克网盘】星际穿越 Interstellar (2160p) 提取码: qk11") == normalize_netdisk_title(
        "星际穿越 interstellar 2160p"
    )
    assert normalize_netdisk_title("星际穿越 4K") != normalize_netdisk_title("星际穿越 1080p")

    hits = [
        # Pair 1: Same normalized URL across 2 sources (one missing pwd, one with #提取码 + tracking query)
        NetdiskHit(
            platform="aliyun",
            title="三体全集 4K",
            url="http://www.aliyundrive.com/s/SameAli1/?from=srcA",
            password="",
            source_id="src_a",
            source_name="源A",
        ),
        NetdiskHit(
            platform="aliyun",
            title="三体全集 4K 珍藏版.mkv",
            url="https://alipan.com/s/SameAli1#提取码:al99",
            password="",
            size_text="12 GB",
            source_id="src_b",
            source_name="源B",
        ),
        # Pair 2: Same (platform, normalized_title) across 2 different share URLs on quark -> pick valid/coded cohesive unit!
        NetdiskHit(
            platform="quark",
            title="【夸克】星际穿越 Interstellar 2160p",
            url="https://pan.quark.cn/s/DeadQuark1",
            password="",
            validity=VALIDITY_EXPIRED,
            source_id="src_a",
            source_name="源A",
        ),
        NetdiskHit(
            platform="quark",
            title="星际穿越 interstellar (2160p) 提取码: qk77",
            url="https://pan.quark.cn/s/LiveQuark2",
            password="qk77",
            validity=VALIDITY_VALID,
            size_text="36 GB",
            source_id="src_c",
            source_name="源C",
        ),
        # Pair 3: Same title on DIFFERENT platform (baidu) -> MUST NOT be collapsed with quark!
        NetdiskHit(
            platform="baidu",
            title="星际穿越 Interstellar 2160p",
            url="https://pan.baidu.com/s/1BaiduMirror",
            password="bd88",
            validity=VALIDITY_UNKNOWN,
            source_id="src_d",
            source_name="源D",
        ),
    ]

    deduped = deduplicate_netdisk_hits(hits)
    assert len(deduped) == 3

    by_plat = {h.platform: h for h in deduped}
    assert set(by_plat.keys()) == {"aliyun", "quark", "baidu"}
    # Aliyun URL duplicate merged metadata & provenance
    assert by_plat["aliyun"].password == "al99"
    assert by_plat["aliyun"].size_bytes is not None
    assert set(by_plat["aliyun"].sources) == {"源A", "源B"}
    # Quark title duplicate picked cohesive live/coded unit and preserved both sources
    assert by_plat["quark"].url == "https://pan.quark.cn/s/LiveQuark2"
    assert by_plat["quark"].password == "qk77"
    assert by_plat["quark"].validity == VALIDITY_VALID
    assert set(by_plat["quark"].sources) == {"源A", "源C"}
    # Baidu cross-platform mirror remained intact
    assert by_plat["baidu"].url == "https://pan.baidu.com/s/1BaiduMirror"

    # Configured netdisk sources must NEVER be removed
    store = NetdiskSourceStore(tmp_path)
    before_sources = store.load()
    assert len(before_sources) >= len(default_netdisk_sources()) >= 28

    w = NetdiskSearchWidget(store=store, embedded_in_discover=True)
    try:
        w.set_hits(hits)
        assert w.table.rowCount() == 3
        assert len(w._sources) == len(before_sources)
        assert len(store.load()) == len(before_sources)
    finally:
        w.shutdown()
        w.close()
        w.deleteLater()
        _flush(app)


def test_end_to_end_aggregated_search_deduplicates_without_dropping_sources(app, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("OG_DISABLE_AUTO_PROBE", "1")
    store = NetdiskSourceStore(tmp_path)
    src_a = NetdiskSource(id="src_a", name="源甲", kind="pansou_api", endpoint="https://a.example.org/api/search")
    src_b = NetdiskSource(id="src_b", name="源乙", kind="pansou_api", endpoint="https://b.example.org/api/search")
    assert store.save([src_a, src_b]) is True

    def _mock_fetcher(url: str, **_kw):
        if "a.example.org" in url:
            body = json.dumps({
                "code": 0,
                "data": {
                    "merged_by_type": {
                        "quark": [
                            {"url": "https://pan.quark.cn/s/dupShare1?from=a", "password": "", "note": "【夸克】流浪地球 4K"},
                            {"url": "https://pan.quark.cn/s/altShareA", "password": "", "note": "【夸克】三体 2160p Remux"},
                        ],
                        "baidu": [
                            {"url": "https://pan.baidu.com/s/1bdEarth1", "password": "bd11", "note": "流浪地球 4K"},
                        ],
                    }
                },
            })
            return 200, body, url
        body = json.dumps({
            "code": 0,
            "data": {
                "merged_by_type": {
                    "quark": [
                        {"url": "https://pan.quark.cn/s/dupShare1#/list/share?pwd=qk11", "password": "qk11", "note": "流浪地球 4K 蓝光"},
                        {"url": "https://pan.quark.cn/s/altShareB", "password": "qk22", "note": "三体 2160p remux 提取码: qk22"},
                    ],
                }
            },
        })
        return 200, body, url

    w = NetdiskSearchWidget(store=store, fetcher=_mock_fetcher, embedded_in_discover=True)
    try:
        w.keyword.setText("流浪地球")
        w.start_search()
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline and w._search_worker is not None:
            _flush(app, 2)
            time.sleep(0.015)
        _flush(app, 4)

        # 2 quark duplicates collapsed -> 2 unique quark hits + 1 baidu cross-platform mirror = 3 total
        assert w.table.rowCount() == 3
        assert w.quick_provider_buttons["all"].text() == "全部 (3)"
        assert w.quick_provider_buttons["quark"].text() == "夸克 (2)"
        assert w.quick_provider_buttons["baidu"].text() == "百度 (1)"
        # Both configured sources remain intact in store & widget
        assert [s.id for s in store.load()] == ["src_a", "src_b"]
        assert [s.id for s in w._sources] == ["src_a", "src_b"]
    finally:
        w.shutdown()
        w.close()
        w.deleteLater()
        _flush(app)


# ====================================================================== 5. Margins, Zero #hex QSS, Tooltips <= 20, Copy Guard
def test_page_discover_margins_zero_hex_tooltips_and_disclosure_hygiene(app, tmp_path: Path) -> None:
    from tests.test_v088_ui_polish import FORBIDDEN_DISCLOSURE_RE
    from tests.test_v091_copy_guard import tooltip_violations

    root = Path(__file__).resolve().parents[1]
    owned_sources = (
        "cozone/gui/studio/page_discover.py",
        "cozone/gui/studio/discover_admission.py",
        "cozone/gui/studio/netdisk_search_widget.py",
        "cozone/gui/studio/netdisk_sources_dialog.py",
    )
    hex_re = re.compile(r"#[0-9a-fA-F]{3,8}\b")
    for rel in owned_sources:
        text = (root / rel).read_text(encoding="utf-8")
        assert hex_re.findall(text) == [], f"Hardcoded #hex literal found in {rel}"
        assert "setParent(None)" not in text, f"Bare setParent(None) found in {rel}"
        assert not FORBIDDEN_DISCLOSURE_RE.search(text), f"Forbidden disclosure found in {rel}"
        tree = ast.parse(text)
        tips = tooltip_violations(rel.replace("cozone/gui/", ""), tree)
        assert tips == [], f"Tooltip > 20 chars in {rel}: {tips}"

    # Verify balanced horizontal margins >= 12px on DiscoverHubPage & standalone NetdiskSearchWidget
    host = _make_stub_host(tmp_path)
    page = DiscoverHubPage(host)
    standalone_nd = NetdiskSearchWidget(store=NetdiskSourceStore(tmp_path), embedded_in_discover=False)
    try:
        m_root = page.layout().contentsMargins()
        assert m_root.left() >= 12 and m_root.right() >= 12 and m_root.left() == m_root.right()
        m_strip = page.state_strip.layout().contentsMargins()
        assert m_strip.left() >= 12 and m_strip.right() >= 12 and m_strip.left() == m_strip.right()

        m_nd = standalone_nd.layout().contentsMargins()
        assert m_nd.left() >= 12 and m_nd.right() >= 12 and m_nd.left() == m_nd.right()
    finally:
        standalone_nd.shutdown()
        standalone_nd.close()
        standalone_nd.deleteLater()
        page.shutdown()
        page.close()
        page.deleteLater()
        _flush(app)
