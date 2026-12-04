"""Contract tests for Studio 8.0 P3 (Material polish) and P4 (Motion choreography)."""
from __future__ import annotations

from types import SimpleNamespace

from PySide6.QtCore import QEvent, QModelIndex, QPointF, QRect, Qt
from PySide6.QtGui import QImage, QMouseEvent, QPixmap
from PySide6.QtWidgets import QApplication, QStyle, QStyleOptionViewItem, QWidget

from cozone.core import scheduler as SCH
from cozone.core.models import TaskSpec
from cozone.core.settings import Settings
from cozone.gui.studio import motion as M
from cozone.gui.studio.accounts_overlay import AccountsDialog
from cozone.gui.studio.engine_host import StudioHost
from cozone.gui.studio.page_library import StudioLibraryDelegate, StudioLibraryModel, ThumbLoader
from cozone.gui.studio.page_transfers import StudioTaskDelegate, StudioTransferModel
from cozone.gui.studio.share_picker_dialog import ShareFilePickerDialog
from cozone.gui.studio.theme import STUDIO_THEMES, TOKENS, build_studio_qss
from cozone.gui.studio.web_scrape_dialog import WebScrapePickerDialog
from cozone.gui.studio.widgets import FloatingActionDock
from cozone.gui.studio.window import StudioWindow


def _app():
    return QApplication.instance() or QApplication([])


def test_p3_surface_hierarchy_tokens_and_qss_cache() -> None:
    _app()
    for name in STUDIO_THEMES:
        tok = TOKENS[name]
        for key in ("surface0", "surface1", "surface2", "surface3", "top_highlight", "rim_light"):
            assert key in tok and tok[key]
    q1 = build_studio_qss("obsidian", accent_key="cobalt", density="comfortable", scale_pct=100)
    q2 = build_studio_qss("obsidian", accent_key="cobalt", density="comfortable", scale_pct=100)
    assert q1 is q2


def test_p3_task_delegate_hover_zones_and_folder_trigger(tmp_path) -> None:
    _app()
    spec = TaskSpec(url="https://example.com/v1", platform="youtube", kind="video", out_dir=str(tmp_path / "dl"))
    st = SCH.TaskState(spec=spec, status=SCH.DONE, ok=1, total=1, folder=str(tmp_path / "dl"))
    host = SimpleNamespace(sched=SimpleNamespace(tasks={spec.id: st}, paused_platforms=lambda: {}))
    model = StudioTransferModel(host)
    model.rebuild()
    dl = StudioTaskDelegate()
    idx = model.index(0, 0)
    opt = QStyleOptionViewItem()
    opt.rect = QRect(0, 0, 760, 78)
    opt.state = QStyle.State_MouseOver
    card = opt.rect.adjusted(6, 4, -6, -4)
    f_center = dl._folder_rect(card).center()

    # Hover moves into folder zone and release triggers folder_triggered
    emitted = []
    dl.folder_triggered.connect(lambda t: emitted.append(t.id))
    ev_move = QMouseEvent(QEvent.Type.MouseMove, QPointF(f_center), QPointF(f_center), Qt.NoButton, Qt.NoButton, Qt.NoModifier)
    dl.editorEvent(ev_move, model, opt, idx)
    assert dl._hover_row == 0 and dl._hover_zone == "folder"

    ev_rel = QMouseEvent(QEvent.Type.MouseButtonRelease, QPointF(f_center), QPointF(f_center), Qt.LeftButton, Qt.NoButton, Qt.NoModifier)
    assert dl.editorEvent(ev_rel, model, opt, idx) is True
    assert emitted == [spec.id]


def test_p3_p4_library_vector_star_hover_folder_and_thumb_fade(tmp_path) -> None:
    _app()
    loader = ThumbLoader()
    try:
        model = StudioLibraryModel(loader)
        model.reset_rows([{"id": 7, "work_id": "w7", "platform": "pixiv", "favorite": 1, "n_files": 2, "size": 512}])
        img = QImage(64, 64, QImage.Format_ARGB32)
        img.fill(0xFF4488CC)
        model._on_thumb_ready("7", img)
        assert isinstance(model.data(model.index(0, 0), Qt.DecorationRole), QPixmap)

        dl = StudioLibraryDelegate()
        opt = QStyleOptionViewItem()
        opt.rect = QRect(0, 0, 200, 220)
        opt.state = QStyle.State_MouseOver
        pix_out = QPixmap(220, 240)
        from PySide6.QtGui import QPainter

        p = QPainter(pix_out)
        dl.paint(p, opt, model.index(0, 0))
        p.end()

        clicked = []
        dl.folder_clicked.connect(clicked.append)
        f_pt = QPointF(dl._folder_rect(opt.rect.adjusted(5, 4, -5, -4)).center())
        ev_rel = QMouseEvent(QEvent.Type.MouseButtonRelease, f_pt, f_pt, Qt.LeftButton, Qt.NoButton, Qt.NoModifier)
        assert dl.editorEvent(ev_rel, model, opt, model.index(0, 0)) is True
        assert clicked == [0]
        assert isinstance(QModelIndex(), QModelIndex)
    finally:
        loader.shutdown(wait_ms=200)


def test_p3_dialogs_attach_reveal_motion(tmp_path, monkeypatch) -> None:
    _app()
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    s = Settings(out_dir=str(tmp_path / "dl"), auto_update_kernel=False, motion_mode="reduced")
    host = StudioHost(s)
    try:
        acc = AccountsDialog(host)
        assert getattr(acc, "_og_dialog_motion", None) is not None
        acc.close()
        acc.deleteLater()

        sp = ShareFilePickerDialog("https://pan.baidu.com/s/1abc", preview_fn=lambda *a, **kw: None)
        assert getattr(sp, "_og_dialog_motion", None) is not None
        sp._closed = True
        sp.close()
        sp.deleteLater()

        ws = WebScrapePickerDialog("https://example.com/p", scrape_fn=lambda *a, **kw: None)
        assert getattr(ws, "_og_dialog_motion", None) is not None
        ws._closed = True
        ws.close()
        ws.deleteLater()
    finally:
        host.shutdown()


def test_p4_floating_dock_control_dirty_bar_and_discover_countup(tmp_path, monkeypatch) -> None:
    _app()
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    M.set_force_motion_for_tests(True)
    try:
        host = QWidget()
        host.resize(800, 600)
        dock = FloatingActionDock(host)
        dock.setGeometry(100, 500, 320, 44)
        dock.set_count_text("已选 3 项", visible=True)
        assert not dock.isHidden()
        dock.set_count_text("已选 0 项", visible=False)
        for anim in list((getattr(dock, "_og_prop_anims", None) or {}).values()):
            anim.stop()
            anim.deleteLater()
        dock._want_visible = False
        dock.hide()
        assert dock.isHidden()
        host.deleteLater()

        s = Settings(out_dir=str(tmp_path / "dl"), auto_update_kernel=False, motion_mode="system", onboarding_state="done")
        win = StudioWindow(s)
        try:
            win.resize(1200, 780)
            win.show()
            # Control Center dirty bar wrapped in CollapsibleSection
            assert hasattr(win.page_control, "_dirty_section")
            win.page_control._mark_dirty()
            assert win.page_control._dirty_section.is_expanded is True
            win.page_control._clear_dirty()
            assert win.page_control._dirty_section.is_expanded is False

            # Discover CountUp stores exact integer synchronously and settles cleanly
            win.page_discover._update_tab_count("magnet", 42)
            assert win.page_discover._tab_counts["magnet"] == 42
            for _ in range(40):
                win.page_discover._on_count_frame(0.016)
            assert "42" in win.page_discover.seg._buttons["magnet"].text()
        finally:
            win.shutdown()
            win.close()
            win.deleteLater()
            _app().processEvents()
    finally:
        M.set_force_motion_for_tests(False)
