"""Capture-page task cards: empty jobs, netdisk code, login note. No network."""
from cozone.gui.capture_guide import merge_access_code


def test_access_code_is_written_where_the_existing_parser_reads_it():
    merged = merge_access_code("https://pan.lanzou.com/abc", "xy12")
    assert merged.endswith(" 提取码：xy12")
    assert "https://pan.lanzou.com/abc" in merged
    again = merge_access_code(merged, "zz99")
    assert again.count("提取码") == 1 and again.endswith("提取码：zz99")
    assert merge_access_code(merged, "a") == "https://pan.lanzou.com/abc"


def test_guide_shows_netdisk_steps_and_hides_works_for_a_share():
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    from cozone.gui.capture_guide import CaptureGuide
    guide = CaptureGuide()
    assert guide.apply(set()) == "empty"
    assert not guide.works.isHidden() and not guide.netdisk.isHidden()
    assert guide.apply({"lanzou"}) == "netdisk"
    assert not guide.netdisk.isHidden() and guide.works.isHidden()
    assert "无需登录" in guide.netdisk_detail.text()
    assert guide.apply({"quark"}) == "netdisk"
    assert not guide.login_btn.isHidden() and guide._platform == "quark"
    assert guide.apply({"douyin"}) == "works"
    assert not guide.works.isHidden() and guide.netdisk.isHidden()
    guide.deleteLater()
    app.processEvents()


def test_login_table_keeps_its_rows_and_marks_netdisk():
    from PySide6.QtWidgets import QApplication
    from cozone.core.settings import LOGIN_PLATFORMS, Settings
    from cozone.gui.login_dialog import LoginManager
    app = QApplication.instance() or QApplication([])
    dlg = LoginManager(settings=Settings())
    assert dlg.table.rowCount() == len(LOGIN_PLATFORMS)
    assert dlg.table.columnCount() == len(LoginManager.COLUMNS)
    from PySide6.QtWidgets import QLabel
    assert any("蓝奏可匿名取链" in label.text() for label in dlg.findChildren(QLabel))
    row = LOGIN_PLATFORMS.index("quark")
    assert "登录后可取链" in dlg.table.item(row, 0).toolTip()
    dlg.focus_platform("quark")
    assert dlg.table.currentRow() == LOGIN_PLATFORMS.index("quark")
    dlg.deleteLater()
    app.processEvents()
