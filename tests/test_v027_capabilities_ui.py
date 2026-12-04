"""Read-only capability navigation, literal evidence and filter/selection behavior."""
from __future__ import annotations

import copy
import os
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtGui import QTextDocument
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from cozone.gui import media_capabilities_dialog as module
from tests import qt_helpers


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture(autouse=True)
def no_external_actions(monkeypatch, fresh_appdata):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("capability viewer may not probe a website, kernel, account or file handler")

    for name in ("subprocess.Popen", "socket.create_connection", "socket.getaddrinfo"):
        monkeypatch.setattr(name, forbidden)
    monkeypatch.setattr("PySide6.QtGui.QDesktopServices.openUrl", forbidden)
    monkeypatch.setattr(os, "startfile", forbidden, raising=False)


def settle():
    QApplication.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def destroy(dialog):
    dialog.close()
    settle()


def fixture_catalog(*, attributes=False):
    evidence = [dict(kind="offline", status="rule_match", checked_at="2026-11-14",
                     note="仅本地规则；不是已验证下载 <b>原文</b>",
                     source_refs=["https://example.invalid/source"]) ]
    rows = [
        dict(id="audio_fixture", name="示例音频平台 <b>原文</b>", media_types=["audio"], mode="adapter",
             verification_level="offline_rule_match", implementation_status="existing_adapter",
             constraints=["公开内容也可能需要授权；不承诺当前链接可下载。"],
             source_refs=["https://example.invalid/audio"], evidence=copy.deepcopy(evidence),
             hosts=["audio.example.invalid"], adapter="yt-dlp:Fixture"),
        dict(id="wechat_fixture", name="示例微信公开视频", media_types=["video", "audio", "image"],
             mode="conditional_capture", verification_level="not_verified",
             implementation_status="integration_pending", constraints=["仅当页面实际提供未保护资源。"],
             source_refs=["https://example.invalid/wechat"], evidence=[], hosts=["wx.example.invalid"], adapter=""),
        dict(id="subtitle_fixture", name="示例字幕直链", media_types=["subtitle", "document"],
             mode="public_page", verification_level="local_fixture", implementation_status="implemented",
             constraints=["本机夹具验证不代表所有网站。"], source_refs=["https://example.invalid/subtitle"],
             evidence=[dict(kind="runtime", status="fixture_verified", checked_at="2026-11-14",
                            note="合成数据", source_refs=[])], hosts=[], adapter=""),
        dict(id="restricted_fixture", name="示例受限视频", media_types=["video"], mode="restricted",
             verification_level="anonymous_probe_blocked", implementation_status="integration_pending",
             constraints=["公开页访问受阻；不应启用隐式下载。"], source_refs=[], evidence=[], hosts=[], adapter=""),
    ]
    if attributes:
        for row in rows:
            row["evidence"] = tuple(SimpleNamespace(**item) for item in row["evidence"])
        return tuple(SimpleNamespace(**item) for item in rows)
    return rows


def choose(combo, value):
    index = combo.findData(value)
    assert index >= 0
    combo.setCurrentIndex(index)
    settle()


@pytest.mark.parametrize("attributes", [False, True], ids=["mappings", "frozen-like"])
def test_literal_metadata_is_never_promoted_to_download_verification(attributes):
    dialog = module.MediaCapabilitiesDialog(capabilities=fixture_catalog(attributes=attributes))
    try:
        dialog.show()
        settle()
        assert dialog.table.columnCount() == 4 and dialog.table.rowCount() == 4
        assert dialog.table.item(0, 3).text() == "离线路由核对"
        assert dialog.title.textFormat() == dialog.boundary.textFormat() == Qt.PlainText
        assert dialog.details_title.text() == "示例音频平台 <b>原文</b>"
        tooltip = QTextDocument()
        tooltip.setHtml(dialog.table.item(0, 0).toolTip())
        assert tooltip.toPlainText() == dialog.table.item(0, 0).text()
        detail = dialog.details.toPlainText()
        assert "仅本地规则；不是已验证下载 <b>原文</b>" in detail
        assert "对应站点：audio.example.invalid" in detail
        assert "https://example.invalid/audio" in detail
        assert "规则匹配" in detail and "规则匹配" != "匿名运行通过"
        dialog.copy_button.click()
        assert QApplication.clipboard().text() == dialog.complete_text()
        assert "不承诺当前链接可下载" in QApplication.clipboard().text()
        assert "已支持" not in dialog.summary.text()
    finally:
        destroy(dialog)


def test_search_media_and_mode_filters_intersect_without_stale_details():
    dialog = module.MediaCapabilitiesDialog(capabilities=fixture_catalog())
    try:
        choose(dialog.media_filter, "audio")
        assert dialog.table.rowCount() == 2
        choose(dialog.mode_filter, "conditional_capture")
        assert dialog.table.rowCount() == 1 and dialog.selected_id == "wechat_fixture"
        assert "集成待验证" in dialog.details.toPlainText()
        dialog.search.setText("微信")
        assert dialog.table.rowCount() == 1
        dialog.search.setText("https://unrelated.invalid")
        assert dialog.table.rowCount() == 0 and dialog.selected_id == ""
        assert not dialog.copy_button.isEnabled() and dialog.complete_text() == ""
        assert "微信" not in dialog.details.toPlainText()
        assert "没有符合条件" in dialog.details.toPlainText()
        assert dialog.summary.text() == "显示 0 / 4 项能力"
        QApplication.clipboard().setText("do not replace on an empty selection")
        dialog.copy_button.click()
        assert QApplication.clipboard().text() == "do not replace on an empty selection"
        dialog.search.clear()
        choose(dialog.media_filter, "")
        choose(dialog.mode_filter, "")
        assert dialog.table.rowCount() == 4 and dialog.copy_button.isEnabled()
        dialog.search.setText("audio.example.invalid")
        assert dialog.table.rowCount() == 1 and dialog.selected_id == "audio_fixture"
        dialog.search.setText("字幕")
        assert dialog.table.rowCount() == 1 and dialog.selected_id == "subtitle_fixture"
    finally:
        destroy(dialog)


def test_replacement_preserves_identity_and_snapshots_mutable_input():
    data = fixture_catalog()
    dialog = module.MediaCapabilitiesDialog(capabilities=data)
    try:
        dialog.table.setCurrentCell(2, 0)
        assert dialog.selected_id == "subtitle_fixture"
        data[0]["name"] = "caller changed name"
        data[2]["constraints"][0] = "caller changed constraint"
        assert dialog.table.item(0, 0).text() != "caller changed name"
        assert "caller changed constraint" not in dialog.details.toPlainText()
        rows = fixture_catalog()
        dialog.set_capabilities(tuple(reversed(rows)))
        assert dialog.selected_id == "subtitle_fixture"
        assert "本机夹具验证不代表所有网站" in dialog.details.toPlainText()
        dialog.set_capabilities(())
        assert not dialog.copy_button.isEnabled() and dialog.table.rowCount() == 0
    finally:
        destroy(dialog)


def test_real_bundled_catalog_load_is_local_and_selectable():
    catalog = {item.id: item for item in module._load_catalog()}
    dialog = module.MediaCapabilitiesDialog()
    try:
        assert dialog.table.rowCount() > 0
        assert dialog.copy_button.isEnabled()
        dialog.search.setText("视频号")
        assert dialog.table.rowCount() > 0
        for row in range(dialog.table.rowCount()):
            dialog.table.setCurrentCell(row, 0)
            assert dialog.table.item(row, 2).text() in ("条件嗅探", "当前受限")
            assert all(value in dialog.details.toPlainText() for value in catalog[dialog.selected_id].constraints)
            assert "可下载" not in dialog.table.item(row, 3).text()
    finally:
        destroy(dialog)


def test_unavailable_catalog_has_an_honest_empty_state_and_can_recover(monkeypatch):
    def unavailable():
        raise ValueError("synthetic malformed catalog")

    monkeypatch.setattr(module, "_load_catalog", unavailable)
    dialog = module.MediaCapabilitiesDialog()
    try:
        assert dialog.table.rowCount() == 0 and not dialog.copy_button.isEnabled()
        assert "目录暂不可用" in dialog.details.toPlainText()
        assert "synthetic" not in dialog.details.toPlainText()
        dialog.set_capabilities(fixture_catalog())
        dialog.search.setText("unmatched")
        assert "没有符合条件" in dialog.details.toPlainText()
        assert "目录暂不可用" not in dialog.details.toPlainText()
    finally:
        destroy(dialog)


def test_filters_and_selected_details_are_keyboard_accessible_at_narrow_width():
    dialog = module.MediaCapabilitiesDialog(capabilities=fixture_catalog())
    try:
        dialog.resize(660, 560)
        dialog.show()
        settle()
        dialog.search.setFocus()
        QTest.keyClicks(dialog.search, "audio")
        assert dialog.table.rowCount() == 2
        QTest.keyClick(dialog.search, Qt.Key_Tab)
        assert dialog.media_filter.hasFocus()
        QTest.keyClick(dialog.media_filter, Qt.Key_Tab)
        assert dialog.mode_filter.hasFocus()
        QTest.keyClick(dialog.mode_filter, Qt.Key_Tab)
        assert dialog.table.hasFocus()
        QTest.keyClick(dialog.table, Qt.Key_Down)
        assert dialog.selected_id == "wechat_fixture"
        assert dialog.details_title.text() == "示例微信公开视频"
        assert dialog.close_button.geometry().right() <= dialog.width()
        assert dialog.splitter.geometry().bottom() < dialog.close_button.geometry().top()
        assert dialog.media_filter.accessibleName() and dialog.mode_filter.accessibleName()
        assert not dialog.close_button.isDefault()
        dialog.search.clear()
        many = []
        for group in range(4):
            for capability in fixture_catalog():
                capability["id"] += str(group)
                many.append(capability)
        dialog.set_capabilities(many)
        dialog.table.setCurrentCell(15, 0)
        dialog.search.setText("示例")
        assert dialog.table.visualItemRect(dialog.table.currentItem()).intersects(dialog.table.viewport().rect())
    finally:
        destroy(dialog)
