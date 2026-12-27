"""COZONE Studio v1.5.0 E03: Control Center Desktop .zip + COZONE-Web Schema v3 .json Capsule UI tests.

100% offline: all filesystem/env state is isolated under ``tmp_path``.
"""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import re
import sqlite3
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication, QFileDialog, QSlider, QWidget
import pytest

from cozone.core import config_backup, settings as _settings_mod
from cozone.core.cinema_models import CinemaItem
from cozone.core.cinema_store import CINEMA_DB_FILENAME, CinemaStore
from cozone.core.legacy_names import LEGACY_APP_NAME
from cozone.core.settings import Settings
from cozone.gui.studio import page_control_center as pcc_mod
from cozone.gui.studio.engine_host import StudioHost
from cozone.gui.studio.page_control_center import ControlCenterPage
from cozone.gui.studio.theme import STUDIO_THEMES, studio_theme
from tools import privacy_gate
from tools.release_gate import FORBIDDEN_DISCLOSURE_RE

REPO_ROOT = Path(__file__).resolve().parents[1]
PCC_PATH = REPO_ROOT / "cozone" / "gui" / "studio" / "page_control_center.py"


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush(app: QApplication, rounds: int = 4) -> None:
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    for _ in range(rounds):
        app.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def _make_isolated_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[StudioHost, Path, Path, Path]:
    app_root = tmp_path / "roaming" / "COZONE"
    cache_root = tmp_path / "local" / "COZONE"
    out_root = tmp_path / "downloads"
    for d in (app_root, cache_root, out_root):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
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


def _seed_rich_desktop_profile(profile_dir: Path) -> None:
    profile_dir.mkdir(parents=True, exist_ok=True)
    (profile_dir / "settings.json").write_text(
        json.dumps({"theme": "light", "ui_accent": "cobalt", "max_tasks": 5}, ensure_ascii=False),
        encoding="utf-8",
    )
    (profile_dir / "live-prefs.json").write_text(
        json.dumps({"favorites": ["cctv1", "cctv5"], "last_channel": "cctv1"}, ensure_ascii=False),
        encoding="utf-8",
    )
    (profile_dir / "live-custom-sources.json").write_text(
        json.dumps(
            {"sources": [{"id": "custom_tv", "name": "公开测试源", "url": "https://example.org/live.m3u"}]},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (profile_dir / "music_library_state.json").write_text(
        json.dumps(
            {
                "favorites": [{"track_id": "qq:1001", "title": "夜曲", "artist": "示例歌手"}],
                "playlists": [{"id": "pl_1", "name": "通勤歌单", "tracks": ["qq:1001"]}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (profile_dir / "ebook_library_state.json").write_text(
        json.dumps(
            {
                "books": [{"book_id": "bk_1", "title": "示例书籍"}],
                "reading_progress": [{"book_id": "bk_1", "chapter_index": 3}],
                "annotations": [{"annotation_id": "ann_1", "book_id": "bk_1", "note_text": "精彩段落"}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    store = CinemaStore(profile_dir / CINEMA_DB_FILENAME)
    try:
        store.toggle_watchlist(
            CinemaItem(
                key="src1:vod42",
                source_id="src1",
                source_name="示例影院源",
                vod_id="vod42",
                title="星际示例剧",
                poster_url="https://example.org/poster.jpg",
            )
        )
        store.save_series_prefs("src1:vod42", skip_intro_sec=90, skip_outro_sec=110)
    finally:
        store.close()


def _sample_web_capsule_json() -> dict:
    return {
        "schema_version": 3,
        "app": "COZONE-Web",
        "exported_at": "2026-12-27T10:30:00.000Z",
        "cinema_state": {
            "watch_history": [
                {
                    "id": "src1:vod101",
                    "source": "src1",
                    "vod_id": "vod101",
                    "title": "网页端追剧示例",
                    "pos_sec": 320,
                    "duration_sec": 2400,
                    "updated_at": 1766831400000,
                }
            ],
            "watchlist": [
                {
                    "id": "src1:vod101",
                    "source": "src1",
                    "vod_id": "vod101",
                    "title": "网页端追剧示例",
                    "added_at": 1766831400000,
                }
            ],
        },
        "cinema_skip_markers": {
            "src1:vod101": {"intro_sec": 85, "outro_sec": 95, "updated_at": 1766831400000}
        },
        "live_prefs": {"favorites": ["cctv1", "cctv6"]},
        "live_custom_sources": [
            {
                "id": "web_live_1",
                "name": "网页自定义台",
                "channels": [{"name": "测试高清台", "url": "https://example.org/stream.m3u8"}],
            }
        ],
        "music_library_state": {
            "favorites": [{"id": "tx:2002", "source": "tx", "title": "示例曲目", "artist": "示例音乐人"}],
            "last_queue": {"tracks": [], "currentIndex": -1, "positionSec": 0},
        },
        "ebook_bookshelf": [{"book_id": "web_bk_1", "title": "网页端电子书"}],
        "ebook_progress": {"web_bk_1": {"book_id": "web_bk_1", "chapter_index": 5, "scroll_ratio": 0.4}},
        "ebook_bookmarks": {
            "web_bk_1": [{"id": "bm1", "chapter_index": 5, "note": "网页端批注内容", "color": "amber"}]
        },
        "ebook_prefs": {"paperTheme": "obsidian", "fontSize": 18},
    }


# ====================================================================== 1. Filters & Preview Formatting


def test_capsule_file_dialog_filters_cover_desktop_zip_and_web_schema_v3_json() -> None:
    imp_filter = ControlCenterPage._CAPSULE_IMPORT_FILTER
    exp_filter = ControlCenterPage._CAPSULE_EXPORT_FILTER

    assert "*.zip *.json" in imp_filter
    assert "COZONE 桌面端" in imp_filter and "*.zip" in imp_filter
    assert "COZONE-Web 网页端" in imp_filter and "Schema v3" in imp_filter and "*.json" in imp_filter

    assert "COZONE 桌面端" in exp_filter and "*.zip" in exp_filter
    assert "COZONE-Web" in exp_filter and "*.json" in exp_filter


def test_format_capsule_preview_distinguishes_desktop_and_web_with_categories(tmp_path: Path) -> None:
    # 1. Real Desktop .zip capsule via config_backup.export_migration_capsule
    src_dir = tmp_path / "desktop_src"
    _seed_rich_desktop_profile(src_dir)
    cap_zip = tmp_path / "desktop_capsule.zip"
    config_backup.export_migration_capsule(cap_zip, base_dir=src_dir, include_sensitive=False)
    desktop_info = config_backup.inspect_backup_capsule(cap_zip)

    desktop_preview = ControlCenterPage._format_capsule_preview(desktop_info)
    assert "来源应用：COZONE 桌面端" in desktop_preview
    assert "Schema v3" in desktop_preview
    assert "来源版本：v" in desktop_preview
    assert "导出时间：未知" not in desktop_preview
    for cat in ("影院片单与跳过点", "直播收藏与自定义源", "音乐歌单", "电子书架与批注"):
        assert cat in desktop_preview, f"Missing category {cat!r} in desktop preview:\n{desktop_preview}"
    assert "常规设置" in desktop_preview
    assert "回滚上次恢复" in desktop_preview

    # 2. COZONE-Web Schema v3 .json info (canonical section names as normalized by E01)
    web_canonical_info = {
        "app": "COZONE-Web",
        "schema_version": 3,
        "version": "",
        "exported_at": "2026-12-27T10:30:00.000Z",
        "sections": {
            "cinema_state.json": 3,
            "live-prefs.json": 2,
            "live-custom-sources.json": 1,
            "music_library_state.json": 4,
            "ebook_library_state.json": 5,
        },
        "total_items": 15,
    }
    web_preview = ControlCenterPage._format_capsule_preview(web_canonical_info)
    assert "来源应用：COZONE-Web 网页端" in web_preview
    assert "来源版本：Schema v3" in web_preview
    assert "导出时间：未知" not in web_preview
    assert "影院片单与跳过点 (3)" in web_preview
    assert "直播收藏与自定义源 (3)" in web_preview
    assert "音乐歌单 (4)" in web_preview
    assert "电子书架与批注 (5)" in web_preview
    assert "共 15 项" in web_preview

    # 3. COZONE-Web info with flat web top-level keys + ms timestamp
    web_flat_info = {
        "app": "COZONE-Web",
        "schema": 3,
        "created_at": 1766831400000,
        "sections": {
            "cinema_state": 2,
            "cinema_skip_markers": 1,
            "live_prefs": 3,
            "live_custom_sources": 2,
            "music_playlists": 4,
            "ebook_bookshelf": 2,
            "ebook_bookmarks": 3,
        },
    }
    flat_preview = ControlCenterPage._format_capsule_preview(web_flat_info)
    assert "来源应用：COZONE-Web 网页端" in flat_preview
    assert "Schema v3" in flat_preview
    assert "导出时间：未知" not in flat_preview
    assert "影院片单与跳过点 (3)" in flat_preview
    assert "直播收藏与自定义源 (5)" in flat_preview
    assert "音乐歌单 (4)" in flat_preview
    assert "电子书架与批注 (5)" in flat_preview

    # 4. Legacy app name still resolves to Desktop source app
    legacy_info = {"app": LEGACY_APP_NAME, "schema": 1, "version": "0.90.0", "sections": {"settings.json": 4}}
    assert ControlCenterPage._format_capsule_source_app(legacy_info) == "COZONE 桌面端"
    assert "Schema v1" in ControlCenterPage._format_capsule_preview(legacy_info)


# ====================================================================== 2. Interactive Import/Export Dialog Flows


def test_control_center_import_dialog_passes_combined_filter_and_web_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app()
    host, app_root, _cache_root, _out_root = _make_isolated_host(tmp_path, monkeypatch)
    toasts: list[str] = []
    host.toast_requested.connect(toasts.append)

    # Seed baseline desktop settings so pre-restore backup has content
    (app_root / "settings.json").write_text(json.dumps({"theme": "dark", "max_tasks": 4}), encoding="utf-8")

    web_json = tmp_path / "cozone_web_capsule_v3.json"
    web_json.write_text(json.dumps(_sample_web_capsule_json(), ensure_ascii=False), encoding="utf-8")

    # If real E01 config_backup already supports COZONE-Web JSON (Wave 2+), assert real inspection too!
    try:
        real_web_info = config_backup.inspect_backup_capsule(web_json)
    except ValueError:
        real_web_info = None
    if real_web_info is not None:
        real_preview = ControlCenterPage._format_capsule_preview(real_web_info)
        assert "COZONE-Web 网页端" in real_preview
        assert "Schema v3" in real_preview
        for cat in ("影院片单与跳过点", "直播收藏与自定义源", "音乐歌单", "电子书架与批注"):
            assert cat in real_preview

    page = ControlCenterPage(host)
    try:
        # 1. Verify QFileDialog.getOpenFileName receives combined *.zip *.json filter
        captured_open: list[tuple] = []
        monkeypatch.setattr(
            QFileDialog,
            "getOpenFileName",
            lambda _parent, title, _dir, flt: (captured_open.append((title, flt)) or (str(web_json), flt)),
        )

        # Deterministic Web capsule inspect/import hooks (works identically in Wave 1 and Wave 2)
        web_inspect_payload = {
            "app": "COZONE-Web",
            "schema": 3,
            "version": "",
            "created_at": 1766831400,
            "sections": {
                "cinema_state.json": 3,
                "live-prefs.json": 2,
                "live-custom-sources.json": 1,
                "music_library_state.json": 1,
                "ebook_library_state.json": 4,
            },
            "total_items": 11,
        }
        monkeypatch.setattr(config_backup, "inspect_backup_capsule", lambda _p: dict(web_inspect_payload))
        imported_calls: list[Path] = []

        def _fake_import(src_path, base_dir=None, **_kw):
            imported_calls.append(Path(src_path))
            return dict(web_inspect_payload["sections"])

        monkeypatch.setattr(config_backup, "import_migration_capsule", _fake_import)

        # Decline confirm first -> preview shown, zero writes, zero pre-restore backup
        prompts: list[tuple[str, str]] = []

        def _decline(_parent, title, body, **_kw):
            prompts.append((title, body))
            return False

        monkeypatch.setattr(pcc_mod, "studio_confirm", _decline)
        assert page.import_config_capsule(None) == {}
        assert captured_open and "*.zip *.json" in captured_open[0][1]
        assert "COZONE-Web 网页端" in captured_open[0][1]
        assert prompts
        body = prompts[0][1]
        assert "来源应用：COZONE-Web 网页端" in body
        assert "Schema v3" in body
        for cat in ("影院片单与跳过点", "直播收藏与自定义源", "音乐歌单", "电子书架与批注"):
            assert cat in body
        assert not imported_calls
        assert config_backup.latest_pre_restore_backup(app_root) is None

        # Accept confirm -> pre-restore snapshot created, restore executed, rollback enabled, toast emitted
        monkeypatch.setattr(pcc_mod, "studio_confirm", lambda *_a, **_k: True)
        res = page.import_config_capsule(None)
        assert res == web_inspect_payload["sections"]
        assert imported_calls == [web_json]
        assert config_backup.latest_pre_restore_backup(app_root) is not None
        assert page.rollback_cfg_btn.isEnabled() is True
        assert any("COZONE-Web 网页端" in t and "已恢复" in t for t in toasts)

        # Verify export dialog filter + automatic suffix resolution (.json vs .zip)
        exp_json = tmp_path / "out_capsule_no_ext"
        captured_save: list[tuple] = []
        monkeypatch.setattr(
            QFileDialog,
            "getSaveFileName",
            lambda _parent, title, _default, flt: (
                captured_save.append((title, flt))
                or (str(exp_json), "COZONE-Web 兼容 JSON 备份 (*.json)")
            ),
        )
        # Restore real inspect_backup_capsule for export verification
        monkeypatch.undo()
        monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
        monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
        monkeypatch.setattr(_settings_mod, "app_dir", lambda: app_root)
        monkeypatch.setattr(_settings_mod, "cache_dir", lambda: _cache_root)
        monkeypatch.setattr(
            QFileDialog,
            "getSaveFileName",
            lambda _parent, title, _default, flt: (
                captured_save.append((title, flt))
                or (str(exp_json), "COZONE-Web 兼容 JSON 备份 (*.json)")
            ),
        )
        exported_path = page.export_config_capsule(None)
        assert exported_path == exp_json.with_suffix(".json")
        assert exported_path.is_file()
        assert captured_save and "*.zip" in captured_save[0][1] and "*.json" in captured_save[0][1]
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        host.shutdown()
        _flush(app)


# ====================================================================== 3. Hygiene, Dialog Lifecycle, Slider Audit & Dual-Theme WCAG


def test_control_center_hygiene_sliders_dialogs_hex_tooltips_and_privacy() -> None:
    needles = privacy_gate.words()
    for path in (PCC_PATH, Path(__file__).resolve()):
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM in {path.name}"
        assert b"\r\n" not in raw and b"\r" not in raw, f"CR/CRLF in {path.name}"
        assert not privacy_gate.hit(path.name.encode("utf-8") + b"\n" + raw, needles), f"Privacy hit in {path.name}"

    src = PCC_PATH.read_text(encoding="utf-8")
    assert FORBIDDEN_DISCLOSURE_RE.findall(src) == []
    assert re.findall(r"#[0-9a-fA-F]{3,8}\b", src) == []

    tree = ast.parse(src)

    # 1. Confirm 0 QSlider / QMenu in page_control_center.py
    assert re.findall(r"\bQSlider\b", src) == []
    assert re.findall(r"\bQMenu\b", src) == []

    # 2. Every *Dialog(self) instantiation inside a function must call deleteLater()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            dialog_calls = [
                n
                for n in ast.walk(node)
                if isinstance(n, ast.Call)
                and isinstance(n.func, ast.Name)
                and n.func.id.endswith("Dialog")
                and n.func.id != "QFileDialog"
            ]
            if dialog_calls:
                has_delete_later = any(
                    isinstance(c, ast.Call)
                    and isinstance(c.func, ast.Attribute)
                    and c.func.attr == "deleteLater"
                    for c in ast.walk(node)
                )
                assert has_delete_later, f"{node.name} instantiates a Dialog without calling deleteLater()"

    # 3. Every static setToolTip literal <= 20 non-whitespace chars
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "setToolTip" and node.args:
            arg = node.args[-1]
            cands: list[str] = []
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                cands.append(arg.value)
            elif isinstance(arg, ast.IfExp):
                for branch in (arg.body, arg.orelse):
                    if isinstance(branch, ast.Constant) and isinstance(branch.value, str):
                        cands.append(branch.value)
            for tip in cands:
                assert len(re.sub(r"\s+", "", tip)) <= 20, f"Tooltip > 20 chars at L{node.lineno}: {tip!r}"


def test_control_center_backup_card_badges_search_no_sliders_and_dual_theme_wcag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app()
    tools_dir = str(REPO_ROOT / "tools")
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    import studio_visual_audit  # type: ignore[import-not-found]

    studio_visual_audit._ensure_offscreen_system_fonts()
    host, app_root, _cache_root, _out_root = _make_isolated_host(tmp_path, monkeypatch)
    for fname in ("library.db", "cinema_state.db", "ebook_library.db"):
        conn = sqlite3.connect(str(app_root / fname))
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE IF NOT EXISTS probe (id INTEGER PRIMARY KEY)")
            conn.commit()
        finally:
            conn.close()

    studio_theme.apply("obsidian", app=app, accent="cobalt", reduced_motion=True, motion_feel="reduced")
    cc = ControlCenterPage(host)
    try:
        # Runtime verification: zero horizontal QSlider children on ControlCenterPage
        assert cc.findChildren(QSlider) == []

        # Backup card badges & searchable copy
        assert cc.backup_desktop_badge.text() == "COZONE 桌面端 · .zip"
        assert cc.backup_web_badge.text() == "COZONE-Web 网页端 · Schema v3 .json"
        for kw in ("网页端", "跳过点", "批注", "歌单"):
            cc._on_search(kw)
            assert bool(cc.backup_card.property("search_hit")) is True
        cc._on_search("")

        cc.resize(1260, 830)
        cc.show()

        # Verify every runtime tooltip <= 20 non-whitespace chars
        for w in cc.findChildren(QWidget):
            tip = (w.toolTip() or "").strip()
            if tip:
                assert len(re.sub(r"\s+", "", tip)) <= 20, f"Runtime tooltip > 20 chars on {w.objectName()}: {tip!r}"

        # Dual-theme WCAG >= 4.5:1 contrast, zero overlap, zero clip audit at 1260x830
        for theme_name in STUDIO_THEMES:
            studio_theme.apply(theme_name, app=app, accent="cobalt", reduced_motion=True, motion_feel="reduced")
            for tab_key in ("general", "network", "engines", "health"):
                cc.select_tab(tab_key)
                if tab_key == "health":
                    cc._scroll_to_card("health", cc.backup_card)
                _flush(app, 5)
                res = studio_visual_audit.audit_widget_tree(
                    cc,
                    page=f"control:{tab_key}",
                    theme=theme_name,
                    theme_mode="hot_switch",
                    size_label="1260x830",
                    dpi_scale=1.0,
                )
                assert res["contrast_violations"] == [], f"{theme_name}/{tab_key}: {res['contrast_violations']}"
                assert res["overlap_violations"] == [], f"{theme_name}/{tab_key}: {res['overlap_violations']}"
                assert res["clip_violations"] == [], f"{theme_name}/{tab_key}: {res['clip_violations']}"
    finally:
        studio_theme.apply("obsidian", app=app, accent="cobalt")
        cc.shutdown()
        cc.close()
        cc.deleteLater()
        host.shutdown()
        _flush(app)
