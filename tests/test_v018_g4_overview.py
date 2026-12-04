"""The v0.18 user-visible layout, platform overview and sites identities."""
import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QContextMenuEvent
from PySide6.QtWidgets import QApplication

from cozone.core import platforms as PF
from cozone.core.models import TaskSpec
from cozone.core.platform_matrix import rows
from cozone.core.settings import Settings
from cozone.core.task_state import TaskState
from cozone.gui.facets import Facet, FacetBar, FacetModel
from cozone.gui import facets as facets_module
from cozone.gui.platform_matrix import PlatformMatrix
from cozone.gui.task_model import TaskModel
from tests import qt_helpers


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture
def bt_open():
    """v0.44: the overview pins the full registry incl. the BT row; the matrix hides BT while the gate is
    closed, so this pre-retirement contract opts back in."""
    from cozone.core import bt_policy

    bt_policy.override_bt_enabled(True)
    yield
    bt_policy.override_bt_enabled(None)


def test_height_queries_do_not_change_overflow_text_and_selection_stays_reachable():
    model = FacetModel()
    keys = [p.key for p in PF.REGISTRY]
    model.set_facets([Facet(k, PF.label(k), i + 1, platform=k, badge="已暂停" if i == 2 else "")
                      for i, k in enumerate(keys)])
    bar = FacetBar("平台", model, multi=True, max_rows=1)
    bar.show()
    model.set_selection({keys[-1]})
    try:
        for width in range(320, 1701, 37):
            bar.resize(width, 28)
            QApplication.processEvents()
            bar._relayout()
            before = (bar.more_chip.label, bar.more_chip.badge, bar.more_chip.accessibleName())
            bar.heightForWidth(width // 3)
            bar.heightForWidth(width * 2)
            assert before == (bar.more_chip.label, bar.more_chip.badge, bar.more_chip.accessibleName())
            assert str(len(bar.hidden_keys)) == bar.more_chip.label.rsplit("+", 1)[-1]
            visible = bar.visible_keys()
            assert visible == [k for k in keys if k in visible]
            assert set(visible) | set(bar.hidden_keys) == set(keys)
            if width >= 700:
                assert keys[-1] in visible and keys[2] in visible
    finally:
        bar.close()
        bar.deleteLater()


def test_matrix_rows_use_snapshots_and_explain_saved_login_without_claiming_validation(bt_open):
    settings = Settings()
    settings.my_platforms = ["instagram"]
    settings.bulk_pacing["instagram"] = {"gap_s": [22, 44], "daily_cap": 123}
    data = rows(settings, {}, {"instagram": ("paused", None)}, login_files={"instagram": True},
                versions={"gallery-dl": ("1.32.18", "bundled")})
    ig = next(row for row in data if row.key == "instagram")
    assert ig.status == "已暂停" and ig.status_role == "warn"
    assert "未验证" in ig.login and "22–44" in ig.pacing and "123" in ig.pacing
    assert "1.32.18" in ig.engine and "Cookie" in ig.detail
    assert [row.key for row in data] == list(PF.keys())
    assert not next(row for row in data if row.key == "youtube").shown
    assert "不会自动更新内核" in next(row for row in data if row.key == "sites").detail


def test_overflow_menu_paints_icons_and_forwards_right_clicks(monkeypatch):
    model = FacetModel()
    model.set_facets([Facet(p.key, p.label, 1000, platform=p.key, badge="需验证" if p.key == "instagram" else "")
                      for p in PF.REGISTRY])
    bar = FacetBar("平台", model, multi=True, max_rows=1)
    bar.resize(400, 28)
    bar.show()
    QApplication.processEvents()
    got, inspected = [], []
    bar.context_requested.connect(lambda key, point: got.append(key))

    class CaptureMenu(facets_module.FacetMenu):
        def exec(self, point):
            self.popup(point)
            QApplication.processEvents()
            for action in self.actions():
                assert action.data() in bar.hidden_keys and not action.icon().isNull()
            first = self.actions()[0]
            inspected.append(first.data())
            position = self.actionGeometry(first).center()
            QApplication.sendEvent(self, QContextMenuEvent(QContextMenuEvent.Mouse, position,
                                                           self.mapToGlobal(position)))
            self.hide()

    monkeypatch.setattr(facets_module, "QMenu", CaptureMenu)
    try:
        bar._open_menu()
        assert inspected and got == inspected
    finally:
        bar.close()
        bar.deleteLater()


def test_matrix_resizes_without_losing_selected_platform_and_navigates():
    widget = PlatformMatrix(rows(Settings(), {}, {}))
    widget.show()
    widget.select_platform("youtube")
    got = []
    widget.modify_requested.connect(got.append)
    try:
        for width, columns in [(800, 5), (1200, 10), (800, 5)]:
            widget.resize(width, 600)
            QApplication.processEvents()
            assert widget.table.columnCount() == columns
            assert widget.table.currentRow() >= 0
            assert widget.table.item(widget.table.currentRow(), 0).data(Qt.UserRole) == "youtube"
        widget.modify.click()
        assert got == ["youtube"]
        assert not widget.table.item(0, 0).icon().isNull()
    finally:
        widget.close()
        widget.deleteLater()


def test_platform_state_pills_fit_at_compact_and_full_width(fresh_appdata):
    import os
    from pathlib import Path
    from cozone.gui import theme

    current = theme.current()
    widget = PlatformMatrix(rows(Settings(), {}, {}, versions={"gallery_dl": ("1.32.18", "bundled"),
                                                              "yt_dlp": ("2026.10.26", "bundled")}))
    output = os.environ.get("OG_V018_PREVIEW_OUT")
    try:
        for variant in ("light", "dark"):
            theme.apply(variant)
            for width in (720, 1280):
                widget.resize(width, 620)
                widget.show()
                QApplication.processEvents()
                columns = widget.table.columnCount()
                for col in ((3 if columns == 10 else 1), columns - 1):
                    for row in range(widget.table.rowCount()):
                        text = widget.table.item(row, col).text()
                        required = widget.table.fontMetrics().horizontalAdvance(text) + theme.PILL_PAD * 2
                        assert widget.table.columnWidth(col) >= required, (text, width, variant)
                assert widget.table.horizontalScrollBar().maximum() == 0, (
                    width, variant, widget.width(), widget.table.viewport().width(),
                    [widget.table.columnWidth(col) for col in range(columns)])
                if output:
                    path = Path(output)
                    path.mkdir(parents=True, exist_ok=True)
                    assert widget.grab().save(str(path / f"platforms-{variant}-{width}.png"))
    finally:
        widget.close()
        widget.deleteLater()
        theme.apply(current)


def test_sites_rows_identify_domain_and_target_without_exposing_the_whole_share_url(og_tmp):
    spec = TaskSpec(url="https://www.deviantart.com/alice/gallery?token=hidden", platform="sites", kind="profile",
                    out_dir=str(og_tmp))
    state = TaskState(spec)
    model = TaskModel()
    model.upsert(state)
    assert model.data(model.index(0, 0)) == "deviantart.com"
    assert model.data(model.index(0, 2)) == "/gallery"
    assert model.data(model.index(0, 0), Qt.ToolTipRole) == "其他网站：deviantart.com"
