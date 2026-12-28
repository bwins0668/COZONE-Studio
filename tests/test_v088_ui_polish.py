"""Offline regression suite for COZONE v0.88 UI polish, HiDPI icons, DWM chrome & release contract."""
from __future__ import annotations

import gc
import re
from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QApplication, QDialog

REPO_ROOT = Path(__file__).resolve().parent.parent
STUDIO_THEMES = ("obsidian", "midnight", "alabaster", "paper")
FORBIDDEN_DISCLOSURE_RE = re.compile(r"javdb|五击|五次|连点|隐藏入口|隐藏工作区", re.IGNORECASE)


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def test_version_is_0_90_0() -> None:
    # C5：v0.89.0 DB 门户改版（Wave B + Wave C 全量落地）版本门禁
    import cozone

    assert cozone.__version__ == "1.10.0"


@pytest.mark.parametrize(
    ("dpr", "expected_px"),
    [
        (1.25, 20),
        (1.5, 24),
        (2.0, 32),
    ],
)
def test_studio_pixmap_fractional_hidpi_anti_burr(qapp, dpr: float, expected_px: int) -> None:
    from cozone.gui.studio.theme import studio_pixmap

    pm = studio_pixmap("search", "#f4f4f6", size=16, dpr=dpr)
    assert isinstance(pm, QPixmap)
    assert not pm.isNull()
    assert pm.width() == expected_px
    assert pm.height() == expected_px
    assert pm.devicePixelRatio() == pytest.approx(expected_px / 16.0)


def test_studio_pixmap_default_dpr_returns_valid_pixmap(qapp) -> None:
    from cozone.gui.studio.theme import studio_pixmap

    pm = studio_pixmap("search", "#f4f4f6", size=16, dpr=None)
    assert isinstance(pm, QPixmap)
    assert not pm.isNull()
    assert pm.width() >= 16
    assert pm.height() >= 16


@pytest.mark.parametrize("theme_name", STUDIO_THEMES)
def test_build_studio_qss_completeness_and_zero_cyan(theme_name: str) -> None:
    from cozone.gui.studio.theme import build_studio_qss

    qss = build_studio_qss(theme_name)
    assert isinstance(qss, str) and qss.strip()

    for selector in (
        "QSplitter::handle",
        "QComboBox QAbstractItemView",
        "QTabWidget::pane",
        'QTabWidget[chromeless="true"]::pane',
        'studioModal="true"',
    ):
        assert selector in qss, f"{selector!r} missing from QSS for theme {theme_name!r}"

    lowered = qss.lower()
    assert "#22d3ee" not in lowered
    assert "rgba(34, 211, 238" not in lowered


def test_apply_studio_chrome_sets_modal_properties_and_survives_theme_toggle_and_deletion(qapp) -> None:
    from cozone.gui.studio.theme import studio_theme
    from cozone.gui.studio.widgets import apply_studio_chrome

    prev_pref = studio_theme.preference
    try:
        dlg = QDialog()
        assert dlg.objectName() == ""

        apply_studio_chrome(dlg, animate=False)
        assert dlg.property("studioModal") is True
        assert dlg.objectName() == "ogStudioModal"
        # Calling apply_studio_chrome again must remain idempotent.
        apply_studio_chrome(dlg, animate=False)
        assert dlg.property("studioModal") is True
        assert dlg.objectName() == "ogStudioModal"

        named_dlg = QDialog()
        named_dlg.setObjectName("customStudioDialog")
        apply_studio_chrome(named_dlg, animate=False)
        assert named_dlg.property("studioModal") is True
        assert named_dlg.objectName() == "customStudioDialog"

        studio_theme.apply("alabaster")
        studio_theme.apply("obsidian")
        qapp.processEvents()

        for widget in (dlg, named_dlg):
            widget.close()
            widget.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        qapp.processEvents()
        del dlg, named_dlg
        gc.collect()

        # Theme toggles after widget deletion must not raise on dead C++ wrappers.
        studio_theme.apply("paper")
        studio_theme.apply("midnight")
        qapp.processEvents()
    finally:
        studio_theme.apply(prev_pref)
        qapp.processEvents()


def test_pill_segment_set_icons_and_theme_refresh(qapp) -> None:
    from cozone.gui.studio.theme import studio_theme
    from cozone.gui.studio.widgets import PillSegment

    prev_pref = studio_theme.preference
    seg = None
    try:
        studio_theme.apply("obsidian")
        seg = PillSegment([("cinema", "影院"), ("browser", "网页")])
        seg.set_icons({"cinema": "film", "browser": "globe"}, size=14)
        qapp.processEvents()

        btn_cinema = seg._buttons["cinema"]
        btn_browser = seg._buttons["browser"]
        assert not btn_cinema.icon().isNull()
        assert not btn_browser.icon().isNull()

        dark_active_img = btn_cinema.icon().pixmap(14, 14).toImage()
        dark_inactive_img = btn_browser.icon().pixmap(14, 14).toImage()
        assert not dark_active_img.isNull()
        assert not dark_inactive_img.isNull()
        assert dark_active_img != dark_inactive_img

        studio_theme.apply("alabaster")
        qapp.processEvents()
        light_active_img = btn_cinema.icon().pixmap(14, 14).toImage()
        assert not btn_cinema.icon().isNull()
        assert not btn_browser.icon().isNull()
        assert light_active_img != dark_active_img

        seg.set_current("browser", emit=False)
        qapp.processEvents()
        assert seg.current == "browser"
        assert not btn_browser.icon().isNull()

        seg.close()
        seg.deleteLater()
        seg = None
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        qapp.processEvents()
        gc.collect()

        studio_theme.apply("obsidian")
        qapp.processEvents()
    finally:
        if seg is not None:
            seg.close()
            seg.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        studio_theme.apply(prev_pref)
        qapp.processEvents()


def test_empty_state_set_content_updates_text_icon_and_cta_cleanly(qapp) -> None:
    from cozone.gui.studio.theme import studio_theme
    from cozone.gui.studio.widgets import EmptyState

    prev_pref = studio_theme.preference
    primary_hits: list[str] = []
    secondary_hits: list[str] = []
    empty: EmptyState | None = EmptyState(
        "初始标题",
        "初始说明",
        icon_name="inbox",
        on_action=lambda: primary_hits.append("primary"),
        on_secondary=lambda: secondary_hits.append("secondary"),
    )
    try:
        studio_theme.apply("obsidian")
        qapp.processEvents()
        assert empty.title_lbl.text() == "初始标题"
        assert empty.sub_lbl.text() == "初始说明"
        assert not empty.sub_lbl.isHidden()
        assert empty.action_btn is None
        assert empty.secondary_btn is None
        initial_icon_img = empty.icon_badge.pixmap().toImage()
        assert not initial_icon_img.isNull()

        empty.set_content(
            "更新标题",
            "更新后的平静提示",
            icon_name="shield",
            action_text="重新连接",
            secondary_text="返回列表",
        )
        assert empty.title_lbl.text() == "更新标题"
        assert empty.sub_lbl.text() == "更新后的平静提示"
        assert not empty.sub_lbl.isHidden()
        assert empty.action_btn is not None
        assert empty.action_btn.text() == "重新连接"
        assert not empty.action_btn.isHidden()
        assert empty.secondary_btn is not None
        assert empty.secondary_btn.text() == "返回列表"
        assert not empty.secondary_btn.isHidden()
        assert empty._btn_wrap is not None
        assert not empty._btn_wrap.isHidden()
        updated_icon_img = empty.icon_badge.pixmap().toImage()
        assert not updated_icon_img.isNull()
        assert updated_icon_img != initial_icon_img

        empty.action_btn.click()
        empty.secondary_btn.click()
        assert primary_hits == ["primary"]
        assert secondary_hits == ["secondary"]

        empty.set_content("仅保留标题", "", action_text="", secondary_text="")
        assert empty.title_lbl.text() == "仅保留标题"
        assert empty.sub_lbl.text() == ""
        assert empty.sub_lbl.isHidden()
        assert empty.action_btn.isHidden()
        assert empty.secondary_btn.isHidden()
        assert empty._btn_wrap.isHidden()

        studio_theme.apply("alabaster")
        qapp.processEvents()
        empty.close()
        empty.deleteLater()
        empty = None
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        qapp.processEvents()
        gc.collect()
        studio_theme.apply("obsidian")
        qapp.processEvents()
    finally:
        if empty is not None:
            empty.close()
            empty.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        studio_theme.apply(prev_pref)
        qapp.processEvents()


@pytest.mark.parametrize(
    "rel_path",
    [
        "README.md",
        "docs/v088-external-test.md",
    ],
)
def test_v088_release_docs_contract(rel_path: str) -> None:
    target = REPO_ROOT / rel_path
    assert target.is_file(), f"Missing required v0.88 release document: {rel_path}"

    text = target.read_text(encoding="utf-8")
    assert "0.88.4" in text, f"{rel_path} must mention version 0.88.4"

    # R2 对账翻转（v0.89 Wave C · 模式退役）：v0.88.3+ 外部测试文档已随「官方接口直连」
    # 版本面向测试者披露 JavDB 入口与官方站点说明（测试交付物，非终端用户营销面），
    # 旧的零披露门禁不再成立——断言翻转为「文档确实披露该入口」。
    matches = FORBIDDEN_DISCLOSURE_RE.findall(text)
    assert matches, f"{rel_path} must document the JavDB entry for the v0.88.4 external test"


@pytest.mark.parametrize(
    "rel_path",
    [
        "README.md",
        "docs/v089-external-test.md",
    ],
)
def test_v089_release_docs_contract(rel_path: str) -> None:
    target = REPO_ROOT / rel_path
    assert target.is_file(), f"Missing required v0.89 release document: {rel_path}"

    text = target.read_text(encoding="utf-8")
    assert "0.89.0" in text, f"{rel_path} must mention version 0.89.0"

    # R2 披露口径沿袭 v0.88（C2 翻转后口径）：发行文档面向测试者披露 JavDB
    # 入口（测试交付物，非终端用户营销面）。
    matches = FORBIDDEN_DISCLOSURE_RE.findall(text)
    assert matches, f"{rel_path} must document the JavDB entry for the v0.89.0 external test"
