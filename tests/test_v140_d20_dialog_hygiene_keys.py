"""COZONE Studio v1.4.0 D20: Player tools unified key hints & dialog/menu deleteLater memory hygiene."""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import re
import time

import pytest
import shiboken6

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QPoint, Qt, QTimer
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QLabel,
    QMenu,
    QPushButton,
    QSpinBox,
    QWidget,
)
import PySide6.QtWidgets as QtWidgets

from cozone.core.cinema_models import CinemaSource
from cozone.core.cinema_sources import CinemaSourceStore
from cozone.gui.studio import cinema_sources_dialog as CSD
from cozone.gui.studio import player_tools as PT
from cozone.gui.studio import widgets_dialogs as WD
from cozone.gui.studio.qt_utils import wcag_contrast
from cozone.gui.studio.theme import STUDIO_THEMES, build_studio_palette, studio_theme


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _flush_qt(qapp: QApplication, rounds: int = 6) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        qapp.processEvents()


def _non_ws_len(text: str) -> int:
    return len(re.sub(r"\s+", "", str(text or "")))


# ==============================================================================
# 1. Reusable exec_and_cleanup_menu / exec_and_cleanup_dialog & Studio Modals
# ==============================================================================
def test_exec_and_cleanup_menu_zero_leak_normal_and_exception(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = QWidget()
    created: list[QMenu] = []
    try:
        for i in range(25):
            menu = QMenu(host)
            act = menu.addAction(f"Item {i}")
            created.append(menu)
            if i % 5 == 0:
                monkeypatch.setattr(menu, "exec", lambda *_a: (_ for _ in ()).throw(RuntimeError("boom")))
                with pytest.raises(RuntimeError, match="boom"):
                    WD.exec_and_cleanup_menu(menu, QPoint(10, 10))
            else:
                monkeypatch.setattr(menu, "exec", lambda *_a, _act=act: _act)
                chosen = WD.exec_and_cleanup_menu(menu, QPoint(10, 10))
                assert chosen is act
            assert menu.testAttribute(Qt.WA_DeleteOnClose) is True

        _flush_qt(qapp)
        assert host.findChildren(QMenu) == []
        assert all(not shiboken6.isValid(m) for m in created)
    finally:
        host.deleteLater()
        _flush_qt(qapp)


def test_exec_and_cleanup_dialog_and_studio_helpers_zero_leak(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = QWidget()
    created: list[QDialog] = []
    try:
        # Direct exec_and_cleanup_dialog with normal return, after_exec callback, and exception path
        for i in range(15):
            dlg = QDialog(host)
            created.append(dlg)
            if i % 5 == 0:
                monkeypatch.setattr(dlg, "exec", lambda: (_ for _ in ()).throw(ValueError("dialog err")))
                with pytest.raises(ValueError, match="dialog err"):
                    WD.exec_and_cleanup_dialog(dlg)
            elif i % 2 == 0:
                monkeypatch.setattr(dlg, "exec", lambda: int(QDialog.Accepted))
                val = WD.exec_and_cleanup_dialog(dlg, after_exec=lambda d, r: (shiboken6.isValid(d), r))
                assert val == (True, int(QDialog.Accepted))
                assert dlg.testAttribute(Qt.WA_DeleteOnClose) is True
            else:
                monkeypatch.setattr(dlg, "exec", lambda: int(QDialog.Rejected))
                assert WD.exec_and_cleanup_dialog(dlg) == int(QDialog.Rejected)

        # Studio helper functions: studio_confirm, studio_prompt, studio_alert
        monkeypatch.setattr(WD.StudioConfirmDialog, "exec", lambda self: int(QDialog.Accepted))
        monkeypatch.setattr(WD.StudioPromptDialog, "exec", lambda self: (self.edit.setText("ok-val"), int(QDialog.Accepted))[1])
        monkeypatch.setattr(WD.StudioAlertDialog, "exec", lambda self: int(QDialog.Accepted))

        for _ in range(15):
            assert WD.studio_confirm(host, "确认", "继续执行？") is True
            assert WD.studio_prompt(host, "输入", "请输入值") == ("ok-val", True)
            WD.studio_alert(host, "提示", "已完成", level="ok")

        # Direct close() on Studio modal subclasses relies on WA_DeleteOnClose
        for cls, args in (
            (WD.StudioConfirmDialog, (host, "标题", "内容")),
            (WD.StudioPromptDialog, (host, "标题", "提示")),
            (WD.StudioAlertDialog, (host, "标题", "告警")),
        ):
            dlg = cls(*args)
            created.append(dlg)
            assert dlg.testAttribute(Qt.WA_DeleteOnClose) is True
            dlg.show()
            dlg.close()

        _flush_qt(qapp)
        assert host.findChildren(QDialog) == []
        assert all(not shiboken6.isValid(d) for d in created)
    finally:
        host.deleteLater()
        _flush_qt(qapp)


def test_real_qt_exec_loop_menu_and_dialog_cleanup(qapp: QApplication) -> None:
    """Verify real C++ QMenu.exec() and QDialog.exec() loops preserve values and leak zero children."""
    host = QWidget()
    try:
        menu_wa: list[bool] = []
        menu = QMenu(host)
        menu.addAction("M  静音")

        def _close_menu() -> None:
            if shiboken6.isValid(menu):
                menu_wa.append(bool(menu.testAttribute(Qt.WA_DeleteOnClose)))
                menu.close()

        QTimer.singleShot(15, _close_menu)
        WD.exec_and_cleanup_menu(menu, QPoint(20, 20))
        assert menu_wa == [True]

        # Real C++ QDialog.exec() with WA_DeleteOnClose=True (no after_exec): Qt deletes on exit cleanly
        dlg = WD.StudioConfirmDialog(host, "真实循环确认", "验证真实 exec() 销毁")
        assert dlg.testAttribute(Qt.WA_DeleteOnClose) is True
        QTimer.singleShot(15, dlg.accept)
        res = WD.exec_and_cleanup_dialog(dlg)
        assert res == int(QDialog.Accepted)

        # Real C++ QDialog.exec() with after_exec (StudioPromptDialog): value_text() survives before deleteLater()
        prompt_dlg = WD.StudioPromptDialog(host, "真实输入", "输入测试", text="v140-token")
        assert prompt_dlg.testAttribute(Qt.WA_DeleteOnClose) is True
        QTimer.singleShot(15, prompt_dlg.accept)
        prompt_res = WD.exec_and_cleanup_dialog(
            prompt_dlg,
            after_exec=lambda d, r: (d.value_text(), r == int(QDialog.Accepted)),
        )
        assert prompt_res == ("v140-token", True)

        _flush_qt(qapp)
        assert host.findChildren(QMenu) == []
        assert host.findChildren(QDialog) == []
        assert not shiboken6.isValid(menu)
        assert not shiboken6.isValid(dlg)
        assert not shiboken6.isValid(prompt_dlg)
    finally:
        host.deleteLater()
        _flush_qt(qapp)


# ==============================================================================
# 2. CinemaSourcesPanel & CinemaSourcesDialog Hygiene (0 Child Leaks)
# ==============================================================================
def test_cinema_sources_menu_diagnostics_and_dialog_zero_leak(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = [
        CinemaSource("s1", "高速线路A", "maccms_json", "https://a.example.org/api", enabled=True),
        CinemaSource("s2", "XML线路B", "maccms_xml", "https://b.example.org/at/xml/", enabled=True),
    ]
    CinemaSourceStore(tmp_path).save(seed)
    monkeypatch.setattr(CSD, "app_dir", lambda: tmp_path)

    seen_menus: list[QMenu] = []
    seen_dialogs: list[QDialog] = []

    class _TrackedMenu(QMenu):
        def exec(self, *_args):  # noqa: A003
            seen_menus.append(self)
            assert self.testAttribute(Qt.WA_DeleteOnClose) is True
            return None

    class _TrackedDialog(QDialog):
        def exec(self):  # noqa: A003
            seen_dialogs.append(self)
            assert self.testAttribute(Qt.WA_DeleteOnClose) is True
            return int(QDialog.Rejected)

    monkeypatch.setattr(QtWidgets, "QMenu", _TrackedMenu)
    monkeypatch.setattr(CSD, "QDialog", _TrackedDialog)
    monkeypatch.setattr(CSD.CinemaSourcesDialog, "exec", lambda self: int(QDialog.Rejected))

    panel = CSD.CinemaSourcesPanel(None)
    try:
        for _ in range(15):
            panel._open_more_menu()
            panel._open_diagnostics()
        _flush_qt(qapp)

        assert len(seen_menus) == 15
        assert len(seen_dialogs) == 15
        assert panel.findChildren(QMenu) == []
        assert panel.findChildren(QDialog) == []
        assert all(not shiboken6.isValid(m) for m in seen_menus)
        assert all(not shiboken6.isValid(d) for d in seen_dialogs)
    finally:
        panel.shutdown()
        panel.deleteLater()
        _flush_qt(qapp)

    # Standalone CinemaSourcesDialog sets WA_DeleteOnClose, shuts down on close/exec, and never leaks
    parent = QWidget()
    dlgs: list[CSD.CinemaSourcesDialog] = []
    try:
        for _ in range(6):
            dlg = CSD.CinemaSourcesDialog(None, parent)
            dlgs.append(dlg)
            assert dlg.objectName() == "ogStudioModal"
            assert dlg.testAttribute(Qt.WA_DeleteOnClose) is True
            WD.exec_and_cleanup_dialog(dlg)
            dlg.shutdown()

        # Also verify close() triggers shutdown + WA_DeleteOnClose cleanup
        dlg_close = CSD.CinemaSourcesDialog(None, parent)
        dlgs.append(dlg_close)
        dlg_close.show()
        dlg_close.close()
        assert dlg_close._shut is True
        assert dlg_close.panel._shut is True

        _flush_qt(qapp)
        assert parent.findChildren(QDialog) == []
        assert all(not shiboken6.isValid(d) for d in dlgs)
    finally:
        parent.deleteLater()
        _flush_qt(qapp)


# ==============================================================================
# 3. PlayerToolsPanel Unified v1.4.0 Key Hints, Tooltips & Menu Cleanup
# ==============================================================================
def test_player_tools_unified_v140_key_hints_tooltips_and_menu_hygiene(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert PT.UNIFIED_PLAYER_KEY_HINTS == (
        ("M", "静音"),
        ("B", "书签"),
        ("X", "减速"),
        ("C", "加速"),
        ("Z", "重置1.0x"),
    )
    assert "(M)" in PT.format_unified_key_hint("mute")
    assert "(B)" in PT.format_unified_key_hint("bookmark")
    assert "(X)" in PT.format_unified_key_hint("speed_down")
    assert "(C)" in PT.format_unified_key_hint("speed_up")
    assert "(Z)" in PT.format_unified_key_hint("speed_reset")
    assert all(_non_ws_len(tip) <= 20 for tip in PT.UNIFIED_PLAYER_TOOLTIPS.values())

    panel = PT.PlayerToolsPanel()
    seen_menus: list[QMenu] = []
    selected_keys: list[str] = []
    panel.key_hint_selected.connect(selected_keys.append)

    class _TrackedKeyMenu(QMenu):
        def exec(self, *_args):  # noqa: A003
            seen_menus.append(self)
            assert self.testAttribute(Qt.WA_DeleteOnClose) is True
            labels = [a.text() for a in self.actions()]
            assert labels == ["M  静音", "B  书签", "X  减速", "C  加速", "Z  重置1.0x"]
            if len(seen_menus) == 1:
                self.actions()[1].trigger()
                return self.actions()[1]
            return None

    monkeypatch.setattr(QtWidgets, "QMenu", _TrackedKeyMenu)
    try:
        assert panel.unified_key_hints() == PT.UNIFIED_PLAYER_KEY_HINTS
        assert "(B)" in panel.bm_badge.toolTip()
        assert panel.keys_btn.toolTip() == PT.UNIFIED_PLAYER_TOOLTIPS["keys"]
        assert panel.header_lbl.toolTip() == PT.UNIFIED_PLAYER_TOOLTIPS["keys"]

        # Every widget tooltip on PlayerToolsPanel stays <= 20 non-whitespace chars
        for w in panel.findChildren(QWidget):
            assert _non_ws_len(w.toolTip()) <= 20, f"{w.objectName()} tooltip too long: {w.toolTip()!r}"

        for _ in range(15):
            panel._open_keys_menu()
        _flush_qt(qapp)

        assert selected_keys == ["B"]
        assert len(seen_menus) == 15
        assert panel.findChildren(QMenu) == []
        assert all(not shiboken6.isValid(m) for m in seen_menus)
    finally:
        panel.shutdown()
        panel.deleteLater()
        _flush_qt(qapp)


# ==============================================================================
# 4. Zero Hardcoded Hex, Pure UTF-8 LF, Static Hygiene & WCAG >= 4.5:1 Contrast
# ==============================================================================
def test_d20_files_zero_hex_utf8_lf_tooltip_cap_and_hygiene_audit() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    studio_dir = repo_root / "cozone" / "gui" / "studio"
    targets = [
        studio_dir / "player_tools.py",
        studio_dir / "cinema_sources_dialog.py",
        studio_dir / "widgets_dialogs.py",
    ]
    hex_re = re.compile(r"#[0-9a-fA-F]{3,8}\b")

    for fp in targets:
        raw = fp.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM forbidden in {fp.name}"
        assert b"\r\n" not in raw, f"CRLF forbidden in {fp.name}"
        text = raw.decode("utf-8")
        tree = ast.parse(text)

        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert not hex_re.search(node.value), f"Hardcoded #hex in {fp.name}:{node.lineno}: {node.value!r}"
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "setToolTip"
                and node.args
                and isinstance(node.args[-1], ast.Constant)
                and isinstance(node.args[-1].value, str)
            ):
                tip = node.args[-1].value
                assert _non_ws_len(tip) <= 20, f"Tooltip > 20 chars in {fp.name}:{node.lineno}: {tip!r}"

        # Every function instantiating QMenu(self) or QDialog(self) MUST enable WA_DeleteOnClose or cleanup helper
        for fn in (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)):
            fn_src = ast.get_source_segment(text, fn) or ""
            if "QMenu(" in fn_src:
                assert "WA_DeleteOnClose" in fn_src and (
                    "exec_and_cleanup_menu" in fn_src or "deleteLater" in fn_src
                ), f"Unprotected QMenu in {fp.name}:{fn.name}"
            if "QDialog(" in fn_src:
                assert "WA_DeleteOnClose" in fn_src and (
                    "exec_and_cleanup_dialog" in fn_src or "deleteLater" in fn_src
                ), f"Unprotected QDialog in {fp.name}:{fn.name}"


def test_d20_obsidian_and_alabaster_wcag_and_1260x830_screenshots(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_sources = [
        CinemaSource("cat_pick", "精选片单站", "rrdynb_catalog", "https://catalog.example.org/list", enabled=True, role="catalog", note="热播目录"),
        CinemaSource("vod_xml_1", "量子 XML 播源", "maccms_xml", "https://xml.example.org/api/at/xml/", enabled=True, role="resolver", note="标准 XML"),
        CinemaSource("vod_json_1", "非凡 JSON 播源", "maccms_json", "https://json1.example.org/api.php/provide/vod/", enabled=True, role="resolver", note="主用节点"),
        CinemaSource("vod_json_2", "稳定缓存节点", "maccms_json", "https://json2.example.org/api.php/provide/vod/", enabled=True, role="resolver", note="缓存备用"),
        CinemaSource("vod_slow", "海外慢速线路", "maccms_json", "https://slow.example.org/api.php/provide/vod/", enabled=True, role="resolver", note="高峰偏慢"),
        CinemaSource("vod_dead", "超时冷却节点", "maccms_json", "https://dead.example.org/api.php/provide/vod/", enabled=True, role="resolver", note="超时冷却"),
        CinemaSource("vod_idle", "未测速备用源", "maccms_json", "https://idle.example.org/api.php/provide/vod/", enabled=False, role="resolver", note="按需启用"),
    ]
    CinemaSourceStore(tmp_path).save(seed_sources)
    (tmp_path / "cinema_health.json").write_text(
        json.dumps({"vod_json_2": {"ewma_ms": 385.0, "ok_cnt": 4, "fail_cnt": 0, "updated_at": time.time()}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(CSD, "app_dir", lambda: tmp_path)

    shot_dir = Path(os.environ.get("D20_SHOTS") or (tmp_path / "screens"))
    shot_dir.mkdir(parents=True, exist_ok=True)
    prev_theme = studio_theme.preference or studio_theme.name

    dlg = CSD.CinemaSourcesDialog(None)
    tools = PT.PlayerToolsPanel()
    try:
        # Populate representative 4-state probe records synchronously for crisp deterministic visuals
        from cozone.core.cinema_sources import classify_source_latency

        dlg.panel._probe_records["vod_xml_1"] = classify_source_latency(probe_result=(True, 168, "可用"))
        dlg.panel._probe_records["vod_json_1"] = classify_source_latency(probe_result=(True, 294, "可用"))
        dlg.panel._probe_records["vod_slow"] = classify_source_latency(probe_result=(True, 1740, "偏慢"))
        dlg.panel._probe_records["vod_dead"] = classify_source_latency(probe_result=(False, 8000, "连接超时"))
        dlg.panel.mark_source_cooldown("vod_dead", True)

        dlg.resize(1260, 830)
        dlg.show()

        for th in ("obsidian", "alabaster"):
            assert th in STUDIO_THEMES
            studio_theme.apply(th, app=qapp)
            qapp.setPalette(build_studio_palette(th, accent_key=studio_theme.accent_key))
            dlg.apply_theme()
            tools.apply_theme()
            _flush_qt(qapp)

            # Verify WCAG >= 4.5:1 contrast for both PlayerToolsPanel and CinemaSourcesDialog/Panel
            pt_toks = PT.player_tools_theme_tokens()
            assert wcag_contrast(pt_toks["text"], pt_toks["surface"]) >= 4.5, th
            assert wcag_contrast(pt_toks["muted"], pt_toks["surface"]) >= 4.5, th
            assert wcag_contrast(pt_toks["badge_fg"], pt_toks["badge_bg"]) >= 4.5, th
            assert wcag_contrast(pt_toks["text"], pt_toks["hover"]) >= 4.5, th
            assert wcag_contrast(pt_toks["text"], pt_toks["pressed"]) >= 4.5, th

            sp_pal = CSD.resolve_sources_panel_palette(th)
            for bg_k in ("bg", "surface", "card", "hover", "sel"):
                for fg_k in ("text_fg", "muted_fg", "ok_fg", "warn_fg", "err_fg"):
                    assert wcag_contrast(sp_pal[fg_k], sp_pal[bg_k]) >= 4.5, (th, fg_k, bg_k)
            assert wcag_contrast(sp_pal["empty_fg"], sp_pal["card2"]) >= 4.5, th

            # Capture exact 1260x830 offscreen screenshot of CinemaSourcesDialog
            dlg.resize(1260, 830)
            _flush_qt(qapp)
            out_png = shot_dir / f"D20_cinema_sources_{th}_1260x830.png"
            pix = dlg.grab()
            assert pix.width() == 1260 and pix.height() == 830
            assert pix.save(str(out_png), "PNG")
            assert out_png.is_file() and out_png.stat().st_size > 4096

            img = QImage(str(out_png))
            assert not img.isNull() and img.width() == 1260 and img.height() == 830
            # Verify screenshot is non-uniform and background polarity matches theme
            bg_sample = img.pixelColor(6, 6)
            if th == "obsidian":
                assert bg_sample.lightness() < 80
            else:
                assert bg_sample.lightness() > 160
    finally:
        tools.shutdown()
        tools.deleteLater()
        dlg.shutdown()
        dlg.close()
        studio_theme.apply(prev_theme, app=qapp)
        _flush_qt(qapp)
