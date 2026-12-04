"""DRAFT: metadata-only capability view; no real website, kernel probe or accounts.

Copy only after review of the companion module and integration.patch. These
tests have not been collected or executed against the frozen repository.
"""
from __future__ import annotations

import copy
import os
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtGui import QTextCursor, QTextDocument
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
from shiboken6 import isValid

from cozone.gui import theme
from cozone.gui.platform_support import PlatformSupportDialog, unavailable_view
from tests import qt_helpers


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture(autouse=True)
def no_external_actions(monkeypatch, fresh_appdata):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("support view may not invoke platform, kernel, Shell, file handler or subprocess")

    monkeypatch.setattr("subprocess.Popen", forbidden)
    monkeypatch.setattr("PySide6.QtGui.QDesktopServices.openUrl", forbidden)
    monkeypatch.setattr(os, "startfile", forbidden, raising=False)
    monkeypatch.setattr(os, "system", forbidden)
    monkeypatch.setattr("socket.create_connection", forbidden)
    monkeypatch.setattr("socket.getaddrinfo", forbidden)


def pump(predicate=lambda: True, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if predicate():
            return True
        time.sleep(.002)
    return bool(predicate())


def view(*, state="unknown", attributes=False):
    data = dict(key="fixture-public", label="示例公开平台 <b>原文</b> &copy;",
        summary="这里只是本机夹具声明，未验证真实站点在线或账号状态。",
        capabilities=(dict(name="单个作品 <img>", value="本机夹具覆盖（示例数据）",
            detail="\n".join(f"第 {i:04d} 行 <b>按原文显示</b> & Token=AbC" for i in range(300))),
            dict(name="主页分页", value="声明但未验证", detail="尚无完整执行证据，不能列为已验证。")),
        accepted_links=(dict(name="单帖", value="https://fixture.example/Case?Token=AbC",
            detail="声明：接受此形态\nrouter：示例本地结果\n证据：本机fixture SHA 示例；不是线上认证。"),),
        refused_links=(dict(name="直播", value="https://fixture.example/live",
            detail="拒绝直播，不发送请求，不创建任务。"),),
        evidence=(dict(name="离线来源 <b>fixture</b>", value="固定SHA的手写本机fixture",
            detail="测试、报告和版本需由core核实；当前是模拟展示数据。"),),
        kernel_version="fixture-kernel 1.2.3", kernel_state=state,
        kernel_reason="证据不足，不能判断；已识别extractor不等于已验证下载。",
        advice=("核对本机证据版本；缺少证据的能力保留未知。", "如使用其他网站路径，请先确认其公开匿名限制。"),
        can_check=True)
    if attributes:
        for key in ("capabilities", "accepted_links", "refused_links", "evidence"):
            data[key] = tuple(SimpleNamespace(**item) for item in data[key])
        return SimpleNamespace(**data)
    return data


@pytest.mark.parametrize("attributes", [False, True], ids=["mapping", "frozen-like-attributes"])
def test_literal_metadata_navigation_and_copy_have_no_implicit_check(attributes):
    dialog = PlatformSupportDialog()
    checks, navigation = [], []
    dialog.check_requested.connect(checks.append)
    dialog.settings_requested.connect(navigation.append)
    try:
        data = view(attributes=attributes)
        dialog.set_view(data)
        dialog.show()
        pump()
        assert checks == [] and navigation == []
        assert dialog.title.textFormat() == dialog.kernel_status.textFormat() == Qt.PlainText
        assert "<b>原文</b> &copy;" in dialog.title.text()
        assert "未核实" in dialog.kernel_status.text() and "在线" not in dialog.kernel_status.text()
        assert "<b>按原文显示</b>" in dialog.details.toPlainText()
        item = dialog.table.item(0, 1)
        assert item.text() == "单个作品 <img>"
        document = QTextDocument()
        document.setHtml(item.toolTip())
        assert document.toPlainText() == item.text()
        dialog.copy_button.click()
        copied = QApplication.clipboard().text()
        assert copied == dialog.complete_text()
        assert "Token=AbC" in copied and "声明但未验证" in copied and "拒绝直播" in copied
        assert checks == []
        dialog.check_button.click()
        assert checks == ["fixture-public"]
        dialog.settings_button.click()
        assert navigation == ["fixture-public"]
    finally:
        dialog.close()


@pytest.mark.parametrize("state,expected", [("unchecked", "尚未核对"), ("checking", "正在核对本地资料"),
    ("compatible", "离线证据版本：匹配"), ("incompatible", "离线证据版本：不匹配"),
    ("missing", "缺少所需内核"), ("unknown", "未核实"), ("invented-green", "未核实")])
def test_kernel_state_is_local_evidence_only_and_unknown_never_becomes_green(state, expected):
    dialog = PlatformSupportDialog()
    try:
        dialog.set_view(view(state=state))
        assert expected in dialog.kernel_status.text()
        assert "网站在线" not in dialog.kernel_status.text()
        assert dialog.check_button.isEnabled() is (state != "checking")
        dialog.set_view(unavailable_view("fixture-public", "示例"))
        assert "未核实" in dialog.kernel_status.text() and not dialog.check_button.isEnabled()
    finally:
        dialog.close()


def test_same_entry_refresh_preserves_current_column_details_selection_and_scroll():
    dialog = PlatformSupportDialog()
    try:
        original = view()
        dialog.set_view(original)
        dialog.show()
        pump()
        dialog.table.setCurrentCell(0, 2)
        cursor = dialog.details.textCursor()
        cursor.movePosition(QTextCursor.End)
        cursor.movePosition(QTextCursor.StartOfLine, QTextCursor.KeepAnchor)
        dialog.details.setTextCursor(cursor)
        bar = dialog.details.verticalScrollBar()
        bar.setValue(max(1, bar.maximum() // 2))
        before = (cursor.position(), cursor.anchor(), cursor.selectedText(), bar.value(),
                  dialog.table.currentColumn(), dialog.table.item(0, 1))
        changed = copy.deepcopy(original)
        changed.update(kernel_state="checking", can_check=False)
        dialog.set_view(changed)
        pump()
        after = dialog.details.textCursor()
        assert (after.position(), after.anchor(), after.selectedText(), bar.value(),
                dialog.table.currentColumn(), dialog.table.item(0, 1)) == before
    finally:
        dialog.close()


@pytest.mark.parametrize("appearance", ["light", "dark"])
@pytest.mark.parametrize("width", [420, 720])
def test_short_window_literal_details_keyboard_buttons_and_close(appearance, width):
    theme.bootstrap(theme=appearance)
    dialog = PlatformSupportDialog()
    dialog.set_view(view())
    dialog.resize(width, 480)
    dialog.show()
    dialog.raise_()
    dialog.activateWindow()
    handle = None
    closed = []
    dialog.closed.connect(closed.append)
    try:
        assert pump(lambda: QApplication.activeWindow() is dialog)
        handle = dialog.windowHandle()
        assert handle is not None and isValid(handle)
        assert (dialog.width(), dialog.height()) == (width, 480)
        dialog.details.setFocus(Qt.TabFocusReason)
        assert pump(lambda: QApplication.focusWidget() is dialog.details)
        try:
            QTest.keyClick(dialog.details, Qt.Key_End, Qt.ControlModifier)
            assert pump(lambda: dialog.details.textCursor().atEnd())
            assert dialog.details.viewport().rect().contains(dialog.details.cursorRect().center())
        finally:
            if isValid(handle):
                QTest.keyRelease(handle, Qt.Key_Control, Qt.NoModifier)
        for button in (dialog.check_button, dialog.settings_button, dialog.copy_button, dialog.close_button):
            point = button.mapTo(dialog, QPoint(0, 0))
            assert button.isVisible() and button.visibleRegion().boundingRect() == button.rect()
            assert dialog.rect().contains(QRect(point, button.size()))
            assert button.width() >= button.minimumSizeHint().width() and button.accessibleName()
            QTest.keyClick(QApplication.focusWidget(), Qt.Key_Tab)
            pump()
            assert QApplication.focusWidget() is button
        QTest.keyClick(dialog, Qt.Key_Escape)
        assert pump(lambda: closed == ["fixture-public"])
    finally:
        if handle is not None and isValid(handle):
            QTest.keyRelease(handle, Qt.Key_Control, Qt.NoModifier)
        if isValid(dialog):
            dialog.close()


def test_settings_integration_keeps_old_tabs_rows_navigation_and_one_support_window(monkeypatch, og_tmp):
    """Requires applying the external integration.patch; no production core provider is assumed."""
    from cozone.core.settings import Settings
    from cozone.gui import settings_dialog as settings_module

    monkeypatch.setattr(settings_module, "yt_solver_text", lambda: ("未执行本地检查", False))
    checks = []
    settings = Settings(out_dir=str(og_tmp / "downloads"), check_updates=False, restore_tasks=False)
    dialog = settings_module.SettingsDialog(settings, tab="platforms", support_provider=lambda key: {
        **view(), "key": key, "label": key + " · 模拟能力"}, support_checker=checks.append)
    try:
        names = [dialog.tabs.tabText(i) for i in range(dialog.tabs.count())]
        assert names == ["常规", "并发与速度", "登录 / Cookie", "网络", "画质与大小", "YouTube", "平台"]
        old_rows = list(dialog.platform_matrix.rows)
        dialog.show()
        pump()
        dialog.platform_matrix.select_platform("youtube")
        dialog.platform_matrix.support.click()
        support = dialog._support_dialog
        assert support is not None and support.platform_key == "youtube"
        dialog.platform_matrix.support.click()
        assert dialog._support_dialog is support
        assert dialog.platform_matrix.rows == old_rows and checks == []
        support.check_button.click()
        assert checks == ["youtube"]
        assert not dialog.set_platform_support_view({**view(), "key": "other-key"})
        support.settings_button.click()
        pump()
        assert dialog.tabs.currentIndex() == settings_module.TABS["concurrency"]
        assert dialog.plat.currentRow() == list(settings_module.PLATFORMS).index("youtube")
        assert dialog.platform_matrix.rows == old_rows
    finally:
        dialog.close()


def test_display_translates_reviewed_names_but_details_and_copy_keep_raw_evidence():
    dialog = PlatformSupportDialog()
    original = view()
    original.update(kernel_version="yt-dlp 2026.11.12 (builtin)",
        capabilities=(dict(name="local-routing", value="声明；尚未完整验证", detail="raw local-routing"),
                      dict(name="offline-engine", value="声明；尚未完整验证", detail="raw offline-engine")),
        accepted_links=(dict(name="unmapped-custom-case", value="https://fixture.example/Post", detail="raw fallback"),),
        refused_links=(dict(name="youtube-refuse", value="https://fixture.example/search", detail="check_id: unknown"),))
    try:
        dialog.set_view(original)
        assert dialog.kernel_status.text() == "离线证据版本：未核实 · yt-dlp 2026.11.12 (程序内置)"
        assert dialog._view == original and original["kernel_state"] == "unknown"
        for raw, display in (("local-routing", "链接识别"), ("offline-engine", "离线引擎提取"),
                             ("youtube-refuse", "搜索链接"), ("unmapped-custom-case", "unmapped-custom-case")):
            row = next(i for i, entry in enumerate(dialog._entries) if entry[1] == raw)
            assert dialog.table.item(row, 1).text() == display
            dialog.table.setCurrentCell(row, 1)
            dialog.table.selectRow(row)
            assert raw in dialog.details.toPlainText()
            assert dialog._identities[row][1] == raw
        dialog.copy_button.click()
        copied = QApplication.clipboard().text()
        assert copied == dialog.complete_text()
        assert all(raw in copied for raw in ("local-routing", "offline-engine", "youtube-refuse", "check_id: unknown", "(builtin)"))
        assert "程序内置" not in copied and "搜索链接" not in copied
        assert "本地兼容：无法判断" in copied
    finally:
        dialog.close()


def test_temporary_settings_close_releases_owner_and_owned_widgets_without_skipping_cleanup(monkeypatch, og_tmp):
    """A closed parentless Settings must not stay alive through its own finished callback.

    Do not apply until the isolated real-Qt causal probe confirms the leak and
    its control. This asserts ownership, not theme performance or elapsed time.
    """
    import gc
    import weakref

    from PySide6.QtCore import QCoreApplication, QEvent

    from cozone.core import settings as settings_core
    from cozone.core import updater
    from cozone.core.settings import Settings
    from cozone.gui import settings_dialog as settings_module

    monkeypatch.setattr(settings_module, "yt_solver_text", lambda: ("未执行本地检查", False))
    monkeypatch.setattr(settings_module, "system_proxy", lambda: None)
    monkeypatch.setattr(settings_core, "system_proxy", lambda: None)
    monkeypatch.setattr(updater, "recorded_versions", lambda: {})
    refs, destroyed, cleanup = {}, [], []
    original_close = settings_module.SettingsDialog._close_platform_support

    def close_support(self):
        # Keep the real cleanup method; this closure holds no Settings instance.
        cleanup.append("finished")
        return original_close(self)

    monkeypatch.setattr(settings_module.SettingsDialog, "_close_platform_support", close_support)

    def create_close_and_drop():
        settings = Settings(out_dir=str(og_tmp / "downloads"), check_updates=False, restore_tasks=False,
                            use_system_proxy=False)
        window = settings_module.SettingsDialog(settings)
        refs["settings"] = weakref.ref(window)
        window.destroyed.connect(lambda _obj=None: destroyed.append("settings"))
        owned = {"tabs": window.tabs, "parallel-control": window.max_tasks,
                 "platform-matrix": window.platform_matrix}
        for name, widget in owned.items():
            refs[name] = weakref.ref(widget)
            widget.destroyed.connect(lambda _obj=None, name=name: destroyed.append(name))
        # Isolate the real finished -> _close_platform_support contract without
        # opening another dialog or starting a kernel/process/account action.
        window._support_binding = SimpleNamespace(close=lambda: cleanup.append("binding"))
        window._support_controller = SimpleNamespace(close=lambda: cleanup.append("controller"))
        window.show()
        QApplication.processEvents()  # deliver this window's existing zero-delay fit callback
        assert window.close()
        assert cleanup == ["finished", "binding", "controller"]
        assert window._support_binding is None and window._support_controller is None
        # Return no QObject. Local strong references die on leaving this scope.

    def flush_owned_lifecycle():
        # A fixed number of normal GC/event turns; no sleep or timing threshold.
        for _ in range(3):
            gc.collect()
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
            QApplication.processEvents()
        gc.collect()

    try:
        create_close_and_drop()
        flush_owned_lifecycle()
        assert refs["settings"]() is None, "closed temporary Settings still has a strong Python owner"
        alive_owned = [name for name, ref in refs.items()
                       if name != "settings" and ref() is not None and isValid(ref())]
        assert alive_owned == [], f"Settings-owned widgets survived owner release: {alive_owned}"
        assert set(destroyed) == set(refs), "all tracked owned C++ widgets must really be destroyed"
        assert cleanup == ["finished", "binding", "controller"], "support cleanup still runs exactly once"
    finally:
        # On a red leak, dispose only the Settings this probe itself constructed.
        # Never enumerate/close/delete arbitrary application widgets.
        survivor = refs.get("settings", lambda: None)()
        if survivor is not None and isValid(survivor):
            survivor.close()
            survivor.deleteLater()
        survivor = None
        flush_owned_lifecycle()
