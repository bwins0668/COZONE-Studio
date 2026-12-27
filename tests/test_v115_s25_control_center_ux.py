"""Contract tests for COZONE Studio v1.1.5 S25:
Control Center Quick-Find, Disposable Cache Slimmer Safety & WCAG Contrast Deduplication.
"""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtGui import QColor, QKeyEvent
from PySide6.QtWidgets import QApplication, QPushButton, QWidget
import pytest

from cozone.core import settings as _settings_mod
from cozone.core.settings import Settings
from cozone.gui.studio import (
    accounts_overlay,
    automation_dialog,
    page_control_center,
    search_history_bar,
    theme as studio_theme_mod,
)
from cozone.gui.studio.engine_host import StudioHost
from cozone.gui.studio.page_control_center import (
    ControlCenterPage,
    PageControlCenter,
    purge_disposable_caches,
    scan_disposable_cache_footprint,
)
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from cozone.gui.studio.widgets import StudioCard
from tools.release_gate import FORBIDDEN_DISCLOSURE_RE

REPO_ROOT = Path(__file__).resolve().parents[1]
OWNED_PROD_FILES = (
    REPO_ROOT / "cozone" / "gui" / "studio" / "page_control_center.py",
    REPO_ROOT / "cozone" / "gui" / "studio" / "accounts_overlay.py",
    REPO_ROOT / "cozone" / "gui" / "studio" / "automation_dialog.py",
    REPO_ROOT / "cozone" / "gui" / "studio" / "search_history_bar.py",
)


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush(app: QApplication, rounds: int = 4) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    for _ in range(rounds):
        app.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def _make_isolated_host(tmp_path: Path, monkeypatch) -> tuple[StudioHost, Path, Path, Path]:
    app_root = tmp_path / "roaming" / "COZONE"
    cache_root = tmp_path / "local" / "COZONE"
    out_root = tmp_path / "downloads"
    for d in (app_root, cache_root, out_root):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setattr(_settings_mod, "app_dir", lambda: app_root)
    monkeypatch.setattr(_settings_mod, "cache_dir", lambda: cache_root)
    s = Settings(out_dir=str(out_root), auto_update_kernel=False, motion_mode="reduced")
    s.check_updates = False
    s.health_probe = False
    host = StudioHost(s)
    host.set_paused(True)
    return host, app_root, cache_root, out_root


# ---------------------------------------------------------------------------
# 1. Deduplicated WCAG contrast helpers & dynamic theme delegation
# ---------------------------------------------------------------------------


def test_s25_contrast_helpers_deduplicated_with_aliases_and_safe_fallback(monkeypatch) -> None:
    _app()
    # All module-level callable aliases remain available
    for mod, names in (
        (
            accounts_overlay,
            ("_luminance", "_rel_luminance", "_contrast_ratio", "_wcag_contrast", "_ensure_min_contrast"),
        ),
        (
            search_history_bar,
            ("_rel_luminance", "_wcag_contrast", "_contrast_ratio", "_ensure_min_contrast", "_ensure_multi_bg_contrast"),
        ),
        (automation_dialog, ("_ensure_min_contrast",)),
    ):
        for name in names:
            assert callable(getattr(mod, name, None)), f"{mod.__name__}.{name} must be callable"

    # Single-source identity: accounts_overlay reuses search_history_bar directly (no duplicated math)
    assert accounts_overlay._rel_luminance is search_history_bar._rel_luminance
    assert accounts_overlay._luminance is search_history_bar._rel_luminance
    assert accounts_overlay._contrast_ratio is search_history_bar._wcag_contrast
    assert accounts_overlay._wcag_contrast is search_history_bar._wcag_contrast
    assert accounts_overlay._ensure_min_contrast is search_history_bar._ensure_min_contrast
    assert automation_dialog._ensure_min_contrast is search_history_bar._ensure_min_contrast

    # AST confirms accounts_overlay no longer defines local duplicate contrast functions
    acc_tree = ast.parse((REPO_ROOT / "cozone" / "gui" / "studio" / "accounts_overlay.py").read_text(encoding="utf-8"))
    local_defs = {n.name for n in acc_tree.body if isinstance(n, ast.FunctionDef)}
    assert {"_luminance", "_contrast_ratio", "_ensure_min_contrast"}.isdisjoint(local_defs)

    # Fallback WCAG math correctness (works whether or not theme exports helpers)
    white = QColor(255, 255, 255)
    black = QColor(0, 0, 0)
    assert search_history_bar._rel_luminance(black) == pytest.approx(0.0, abs=1e-6)
    assert search_history_bar._rel_luminance(white) == pytest.approx(1.0, abs=1e-6)
    assert accounts_overlay._contrast_ratio(white, black) == pytest.approx(21.0, rel=1e-3)
    assert accounts_overlay._contrast_ratio(white, white) == pytest.approx(1.0, abs=1e-6)

    for th in STUDIO_THEMES:
        studio_theme.apply(th)
        tok = studio_theme.token
        fixed_err = accounts_overlay._ensure_min_contrast(tok("err"), tok("err_bg"), minimum=4.5)
        assert accounts_overlay._contrast_ratio(QColor(fixed_err), QColor(tok("err_bg"))) >= 4.5

    # Dynamic delegation when theme.py exports canonical WCAG utilities
    seen: list[str] = []

    def _fake_lum(c):
        seen.append("lum")
        qc = c if isinstance(c, QColor) else QColor(str(c))
        return 1.0 if qc.red() > 128 else 0.0

    def _fake_ratio(fg, bg):
        seen.append("ratio")
        return 21.0 if fg != bg else 1.0

    def _fake_ensure(fg, bgs, *, min_ratio=4.5, fallback_hex=None):
        seen.append("ensure")
        return QColor(255, 255, 255).name()

    monkeypatch.setattr(studio_theme_mod, "relative_luminance", _fake_lum, raising=False)
    monkeypatch.setattr(studio_theme_mod, "wcag_contrast_ratio", _fake_ratio, raising=False)
    monkeypatch.setattr(studio_theme_mod, "ensure_wcag_contrast", _fake_ensure, raising=False)

    assert search_history_bar._rel_luminance(white) == 1.0
    assert accounts_overlay._contrast_ratio(white, black) == 21.0
    out_hex = accounts_overlay._ensure_min_contrast(QColor(20, 20, 20).name(), QColor(20, 20, 20).name(), minimum=4.5)
    assert QColor(out_hex).isValid()
    assert {"lum", "ratio", "ensure"}.issubset(set(seen))

    # Safe fallback if theme helper raises unexpectedly
    monkeypatch.setattr(
        studio_theme_mod,
        "wcag_contrast_ratio",
        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("boom")),
        raising=False,
    )
    assert search_history_bar._wcag_contrast(white, black) == pytest.approx(21.0, rel=1e-3)


# ---------------------------------------------------------------------------
# 2. Control Center "搜索设置项" Quick-Filter: Filter, Highlight & Scroll
# ---------------------------------------------------------------------------


def test_s25_control_center_quick_filter_highlights_and_scrolls_matching_cards(tmp_path: Path, monkeypatch) -> None:
    app = _app()
    assert PageControlCenter is ControlCenterPage
    host, _app_root, _cache_root, _out_root = _make_isolated_host(tmp_path, monkeypatch)
    studio_theme.apply("obsidian", app=app, reduced_motion=True, motion_feel="reduced")
    cc = PageControlCenter(host)
    try:
        cc.resize(1280, 820)
        cc.show()
        _flush(app, 4)

        assert cc.search_label.text() == "搜索设置项"
        assert cc.search_box.accessibleName() == "搜索设置项"
        assert cc.search_box.placeholderText() == ""
        assert cc.page_header.height() < 120
        assert set(cc._quick_filter_chips.keys()) == {"代理", "下载目录", "主题", "缓存", "快捷键"}

        expectations = (
            ("代理", "network", "controlProxySpeedCard"),
            ("下载目录", "general", "controlDownloadDirCard"),
            ("主题", "general", "controlThemeCard"),
            ("缓存", "health", "tempCacheSlimCard"),
            ("快捷键", "general", "controlShortcutsCard"),
        )
        for query, expected_tab, expected_card_obj in expectations:
            cc.search_box.setText(query)
            _flush(app, 4)
            assert cc.sub_seg.current == expected_tab, f"query={query!r} landed on {cc.sub_seg.current!r}"
            assert cc.search_empty.isHidden() and not cc.stack.isHidden()
            assert cc._quick_filter_chips[query].isChecked() is True
            assert "匹配" in cc.search_status_lbl.text() and not cc.search_status_lbl.isHidden()

            target_card = cc._section_pages[expected_tab].findChild(StudioCard, expected_card_obj)
            assert target_card is not None, f"Missing card {expected_card_obj}"
            assert target_card.isVisible() is True
            assert bool(target_card.property("search_hit")) is True
            assert cc._last_scrolled_card_ref is not None and cc._last_scrolled_card_ref() is target_card

            # Confirm card is actually scrolled within visible viewport bounds
            sc = cc._section_scrolls[expected_tab]
            vp = sc.viewport()
            top_in_vp = target_card.mapTo(vp, target_card.rect().topLeft()).y()
            bot_in_vp = target_card.mapTo(vp, target_card.rect().bottomLeft()).y()
            assert bot_in_vp > 0 and top_in_vp < vp.height(), (
                f"Card {expected_card_obj} not scrolled into viewport: top={top_in_vp}, bot={bot_in_vp}, h={vp.height()}"
            )

        # Quick-filter chip toggles cleanly on click
        cc._quick_filter_chips["快捷键"].click()
        _flush(app, 3)
        assert cc.search_box.text() == ""
        assert cc.search_status_lbl.isHidden()
        assert cc._dirty is False

        # Escape clears non-empty search box
        cc._quick_filter_chips["缓存"].click()
        _flush(app, 3)
        assert cc.search_box.text() == "缓存"
        esc = QKeyEvent(QEvent.Type.KeyPress, Qt.Key_Escape, Qt.NoModifier)
        QApplication.sendEvent(cc.search_box, esc)
        _flush(app, 3)
        assert cc.search_box.text() == ""
        all_cards = [c for p in cc._section_pages.values() for c in p.findChildren(StudioCard)]
        assert all(not bool(c.property("search_hit")) for c in all_cards)
        assert cc._dirty is False
    finally:
        cc.shutdown()
        cc.close()
        cc.deleteLater()
        host.shutdown()
        _flush(app)


# ---------------------------------------------------------------------------
# 3. "临时缓存瘦身" Overview MB Footprint & Safe 1-Click Cleanup Guard
# ---------------------------------------------------------------------------


def _seed_sqlite_db(path: Path) -> bytes:
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS s25_keep(id INTEGER PRIMARY KEY, title TEXT)")
        conn.execute("INSERT INTO s25_keep(title) VALUES ('keep-me-forever')")
        conn.commit()
    finally:
        conn.close()
    return path.read_bytes()


def test_s25_temp_cache_slimmer_overview_and_safe_cleanup_protects_all_user_data(tmp_path: Path, monkeypatch) -> None:
    app = _app()
    host, app_root, cache_root, out_root = _make_isolated_host(tmp_path, monkeypatch)

    # Seed disposable caches (~2.5 MB total across poster/cover/EPG/stream/temp)
    disposable_files = [
        app_root / "poster_cache" / "movie_01.jpg",
        app_root / "thumbs" / "thumb_01.webp",
        app_root / "cinema_posters" / "c_01.jpg",
        cache_root / "cover_cache" / "album_01.png",
        cache_root / "ebook_covers" / "book_01.jpg",
        cache_root / "live-logos" / "cctv.png",
        cache_root / "epg_cache" / "guide.xml",
        cache_root / "live-epg-cache.json",
        app_root / "stream_cache" / "seg_001.ts",
        cache_root / "media_temp" / "preview.tmp",
        app_root / "probe_tmp" / "probe.dat",
        cache_root / "temp_cache" / "scratch.bin.cache",
        cache_root / "ebook_cache" / "chapter_01.html",
    ]
    chunk = b"X" * (200 * 1024)  # 200 KiB each -> 13 * 200 KiB = 2600 KiB (~2.54 MB)
    for fp in disposable_files:
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_bytes(chunk)

    # Seed protected user files (including .db, settings, tasks*, subscriptions, bridge, cookies, downloads)
    protected_bytes: dict[Path, bytes] = {}
    for db_name in ("library.db", "cinema_state.db", "music_library.db", "ebook_library.db"):
        db_p = app_root / db_name
        protected_bytes[db_p] = _seed_sqlite_db(db_p)

    # Adversarial protected files planted INSIDE disposable cache dir must STILL be refused!
    adv_db = app_root / "poster_cache" / "do_not_delete.db"
    protected_bytes[adv_db] = _seed_sqlite_db(adv_db)
    adv_settings = app_root / "poster_cache" / "settings.json"
    adv_settings.write_text('{"adversarial": true}', encoding="utf-8")
    protected_bytes[adv_settings] = adv_settings.read_bytes()

    json_payloads = {
        app_root / "settings.json": json.dumps({"theme": "obsidian", "out_dir": str(out_root)}),
        app_root / "settings.json.bak": json.dumps({"theme": "obsidian"}),
        app_root / "tasks.json": json.dumps([{"id": "t1", "status": "done"}]),
        app_root / "tasks_readonly_delta.json": json.dumps({"delta": []}),
        app_root / "tasks_archive.jsonl": '{"id":"arch1"}\n',
        app_root / "subscriptions.json": json.dumps([{"id": "sub1"}]),
        app_root / "browser_bridge.json": json.dumps({"token": "keep-bridge"}),
        app_root / "cookies" / "bilibili.txt": ".bilibili.com\tTRUE\t/\tFALSE\t0\tSESSDATA\tkeep\n",
        out_root / "user_video.mp4": "REAL_USER_DOWNLOAD_VIDEO_BYTES",
    }
    for fp, text in json_payloads.items():
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(text, encoding="utf-8")
        protected_bytes[fp] = fp.read_bytes()

    stats_before = scan_disposable_cache_footprint(app_root, cache_root, exclude_dirs=(out_root,))
    assert stats_before["file_count"] == len(disposable_files)
    assert stats_before["total_mb"] == pytest.approx((len(disposable_files) * len(chunk)) / (1024 * 1024), abs=0.02)

    cc = PageControlCenter(host)
    try:
        cc.resize(1280, 820)
        cc.select_tab("health")
        cc.show()
        w_deadline = time.perf_counter() + 5.0
        while time.perf_counter() < w_deadline:
            _flush(app, 2)
            if cc._health_worker is None and cc.temp_cache_size_lbl.text() != "0.00 MB":
                break
            time.sleep(0.01)

        # Storage overview row shows footprint in MB and safe 1-click CTA
        assert cc.temp_cache_row.isVisible() is True
        assert "MB" in cc.temp_cache_size_lbl.text()
        assert cc.temp_cache_size_lbl.text() == f"{stats_before['total_mb']:.2f} MB"
        assert "缩略图与海报" in cc.temp_cache_detail_lbl.text()
        assert "EPG" in cc.temp_cache_detail_lbl.text()
        assert "流媒体与临时" in cc.temp_cache_detail_lbl.text()
        assert cc.temp_cache_clean_btn.text() == "清理临时缓存"

        # Click 1-click cleanup button & wait for async worker completion
        cc.temp_cache_clean_btn.click()
        deadline = time.perf_counter() + 6.0
        while time.perf_counter() < deadline:
            _flush(app, 3)
            if cc.temp_cache_clean_btn.isEnabled() and cc.temp_cache_size_lbl.text() == "0.00 MB":
                break
            time.sleep(0.01)

        assert cc.temp_cache_clean_btn.isEnabled() is True
        assert cc.temp_cache_size_lbl.text() == "0.00 MB"
        assert cc.temp_cache_badge.text() == "已精简"
        assert "已清理" in cc.slimmer_summary_lbl.text()

        # Every disposable cache file was removed
        for fp in disposable_files:
            assert not fp.exists(), f"Disposable cache file was not removed: {fp}"

        # Every protected file (including .db, settings, tasks*, subscriptions, bridge, cookies, downloads) is 100% intact
        for fp, expected_bytes in protected_bytes.items():
            assert fp.is_file(), f"Protected user file was deleted: {fp}"
            assert fp.read_bytes() == expected_bytes, f"Protected user file was modified: {fp}"

        # Idempotent second run reports 0 freed cleanly
        res2 = purge_disposable_caches(app_root, cache_root, exclude_dirs=(out_root,))
        assert res2["removed_files"] == 0 and res2["freed_bytes"] == 0
    finally:
        cc.shutdown()
        cc.close()
        cc.deleteLater()
        host.shutdown()
        _flush(app)


# ---------------------------------------------------------------------------
# 4. Static Hygiene (#hex, tooltips <= 20 chars, LF, no disclosure) & 4-Theme Visual Audit
# ---------------------------------------------------------------------------


def test_s25_static_hygiene_zero_hex_short_tooltips_and_disclosure() -> None:
    for path in OWNED_PROD_FILES:
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {path.name}"
        assert b"\r\n" not in raw, f"CRLF found in {path.name}"
        src = raw.decode("utf-8")
        assert FORBIDDEN_DISCLOSURE_RE.findall(src) == [], f"Forbidden disclosure in {path.name}"
        hex_hits = re.findall(r"#[0-9a-fA-F]{3,8}\b", src)
        assert hex_hits == [], f"Hardcoded #hex color found in {path.name}: {hex_hits}"

        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "setToolTip":
                if node.args and isinstance(node.args[-1], ast.Constant) and isinstance(node.args[-1].value, str):
                    tip = re.sub(r"\s+", "", node.args[-1].value)
                    assert len(tip) <= 20, f"{path.name}:{node.lineno} tooltip > 20 chars: {node.args[-1].value!r}"


def test_s25_control_center_four_theme_visual_audit_zero_violations(tmp_path: Path, monkeypatch) -> None:
    app = _app()
    tools_dir = str(REPO_ROOT / "tools")
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    import studio_visual_audit  # type: ignore[import-not-found]

    host, app_root, cache_root, _out_root = _make_isolated_host(tmp_path, monkeypatch)
    # Seed modest cache so overview row displays live MB readout in audit
    (app_root / "poster_cache").mkdir(parents=True, exist_ok=True)
    (app_root / "poster_cache" / "demo.jpg").write_bytes(b"P" * (512 * 1024))
    (cache_root / "epg_cache").mkdir(parents=True, exist_ok=True)
    (cache_root / "epg_cache" / "epg.xml").write_bytes(b"E" * (256 * 1024))

    cc = PageControlCenter(host)
    try:
        cc.resize(1280, 820)
        cc.show()
        for theme_name in STUDIO_THEMES:
            studio_theme.apply(theme_name, app=app, reduced_motion=True, motion_feel="reduced")
            for tab_key in ("general", "health"):
                cc.select_tab(tab_key)
                _flush(app, 5)
                res = studio_visual_audit.audit_widget_tree(
                    cc,
                    page=f"control:{tab_key}",
                    theme=theme_name,
                    theme_mode="hot_switch",
                    size_label="1280x820",
                    dpi_scale=1.0,
                )
                assert res["contrast_violations"] == [], f"{theme_name}/{tab_key}: {res['contrast_violations']}"
                assert res["overlap_violations"] == [], f"{theme_name}/{tab_key}: {res['overlap_violations']}"
                assert res["clip_violations"] == [], f"{theme_name}/{tab_key}: {res['clip_violations']}"
    finally:
        studio_theme.apply("obsidian", app=app)
        cc.shutdown()
        cc.close()
        cc.deleteLater()
        host.shutdown()
        _flush(app)
