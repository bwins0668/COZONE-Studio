"""Contract tests for Studio 8.0 P2: FrameClock, PhysicsSpring, incremental models & elevation hygiene."""
from __future__ import annotations

import time
from types import SimpleNamespace

from PySide6.QtCore import QItemSelectionModel
from PySide6.QtGui import QImage
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QApplication, QWidget

from cozone.core import scheduler as SCH
from cozone.core.models import TaskSpec
from cozone.core.settings import Settings
from cozone.gui.frame_clock import FrameClock
from cozone.gui.studio import motion as M
from cozone.gui.studio.page_library import StudioLibraryModel, ThumbLoader
from cozone.gui.studio.page_transfers import StudioTransferModel
from cozone.gui.studio.widgets import KpiMetricCard, StatusBadge, attach_elevation
from cozone.gui.studio.window import StudioWindow


def _app():
    return QApplication.instance() or QApplication([])


def test_p2_physics_spring_preserves_velocity_on_retarget() -> None:
    sp = M.PhysicsSpring(0.0, 100.0, stiffness=380.0, damping=30.0)
    for _ in range(4):
        sp.step(1.0 / 60.0)
    mid_pos = sp.position
    mid_vel = sp.velocity
    assert 0.0 < mid_pos < 100.0
    assert mid_vel > 50.0

    # Retarget mid-flight: velocity must be preserved cleanly (not reset to 0)
    sp.retarget(20.0)
    assert sp.velocity == mid_vel
    assert not sp.settled

    for _ in range(180):
        sp.step(1.0 / 60.0)
        if sp.settled:
            break
    assert sp.settled
    assert sp.position == 20.0
    assert sp.velocity == 0.0


def test_p2_studio_window_mounts_and_closes_frame_clock(tmp_path, monkeypatch) -> None:
    _app()
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    M.set_force_motion_for_tests(True)
    try:
        s = Settings(out_dir=str(tmp_path / "dl"), auto_update_kernel=False, motion_mode="system", onboarding_state="done")
        win = StudioWindow(s)
        win.resize(1200, 780)
        win.show()
        try:
            assert isinstance(win.frame_clock, FrameClock)
            assert M.window_frame_clock(win.page_transfers) is win.frame_clock
            assert win.frame_clock.diagnostics()["active_subscribers"] == 0

            # Flash toast activates shared bar clock, dismiss returns active subscribers to 0
            win.toast.flash("P2 FrameClock toast", duration_ms=1200)
            assert win.frame_clock.diagnostics()["active_subscribers"] >= 1
            for it in list(win.toast._items):
                it._close()
            _app().processEvents()
            assert win.frame_clock.diagnostics()["active_subscribers"] == 0

            # Shimmer activates only when running tasks exist and TransfersPage is visible
            win.switch_page("transfers")
            # Settle NavRail spring launched by switch_page so FrameClock subscriber count is purely shimmer
            for drv in list((getattr(win.nav_rail, "_og_spring_anims", None) or {}).values()):
                drv.stop(invoke_finished=True)
            assert win.frame_clock.diagnostics()["active_subscribers"] == 0
            assert not win.page_transfers._shimmer_timer.isActive()
            spec = TaskSpec(url="https://example.com/v1", platform="youtube", kind="video", out_dir=str(tmp_path / "dl"))
            st = win.sched.tasks[spec.id] = SCH.TaskState(spec=spec, status=SCH.RUNNING, ok=1, total=5)
            win.page_transfers.refresh()
            assert win.frame_clock.diagnostics()["active_subscribers"] == 1
            st.status = SCH.DONE
            win.page_transfers.refresh()
            assert win.frame_clock.diagnostics()["active_subscribers"] == 0
        finally:
            clk = win.frame_clock
            win.shutdown()
            win.close()
            win.deleteLater()
            _app().processEvents()
        assert clk._closed is True
    finally:
        M.set_force_motion_for_tests(False)


def test_p2_transfer_model_incremental_updates_and_reorder(tmp_path) -> None:
    _app()
    tasks = {}
    out_dir = str(tmp_path / "dl")
    for i in range(1000):
        spec = TaskSpec(url=f"https://example.com/item/{i}", platform="youtube", kind="video", out_dir=out_dir)
        tasks[spec.id] = SCH.TaskState(
            spec=spec,
            status=SCH.QUEUED,
            ok=0,
            total=10,
            cur_name=f"Task {i}",
            order=i,
        )
    host = SimpleNamespace(sched=SimpleNamespace(tasks=tasks))
    model = StudioTransferModel(host)
    sel_model = QItemSelectionModel(model)
    spy_reset = QSignalSpy(model.modelReset)
    spy_changed = QSignalSpy(model.dataChanged)
    spy_layout = QSignalSpy(model.layoutChanged)

    assert model.rebuild() is True
    assert model.rowCount() == 1000
    assert spy_reset.count() == 1

    # Select row 10 (task 10) before incremental mutations & reorder
    t0 = tasks[list(tasks.keys())[0]]
    t10 = tasks[list(tasks.keys())[10]]
    t15 = tasks[list(tasks.keys())[15]]
    sel_model.select(model.index(10, 0), QItemSelectionModel.ClearAndSelect)

    # Mutate progress on row -> ZERO modelReset, surgical dataChanged only
    t0.ok = 4
    t0.speed = 2_400_000.0
    did_reset = model.rebuild()
    assert did_reset is False
    assert spy_reset.count() == 1
    assert spy_changed.count() >= 1

    # Status change moving row 15 to top -> layoutChanged instead of reset, selection preserved on t10
    t15.status = SCH.FAILED
    t15.ended = time.time()
    did_reset = model.rebuild()
    assert did_reset is False
    assert spy_reset.count() == 1
    assert spy_layout.count() >= 1
    assert model.task_at(0).id == t15.id
    sel_rows = [idx.row() for idx in sel_model.selectedIndexes()]
    assert len(sel_rows) == 1 and model.task_at(sel_rows[0]).id == t10.id


def test_p2_animate_spring_runs_on_frame_clock_and_cleans_up() -> None:
    _app()
    M.set_force_motion_for_tests(True)
    try:
        win = QWidget()
        clk = M.attach_window_frame_clock(win)
        seen = []
        drv = M.animate_spring(win, "s1", 0.0, 120.0, seen.append, stiffness=380.0, damping=30.0)
        assert drv is not None
        assert clk.diagnostics()["active_subscribers"] == 1
        drv.retarget(30.0, on_value=seen.append, on_finished=None, stiffness=380.0, damping=30.0)
        assert clk.diagnostics()["active_subscribers"] == 1
        for _ in range(180):
            drv._tick(time.perf_counter())
            if drv._closed:
                break
        assert drv._closed
        assert seen[-1] == 30.0
        assert clk.diagnostics()["active_subscribers"] == 0
        clk.close()
        win.deleteLater()
    finally:
        M.set_force_motion_for_tests(False)


def test_p2_no_graphics_effect_and_no_inline_badge_stylesheet() -> None:
    _app()
    host = QWidget()
    badge = StatusBadge("活跃", "ok", host)
    assert badge.styleSheet() == ""
    badge.set_badge("异常", "err")
    assert badge._role == "err"
    assert badge.styleSheet() == ""

    kpi = KpiMetricCard("速度", "12.5 MB/s", role="accent", parent=host)
    assert kpi.value_lbl.styleSheet() == ""

    assert attach_elevation(host, blur=24, y_offset=6, alpha=90) is None
    assert host.graphicsEffect() is None
    host.deleteLater()


def test_p2_library_model_sync_rows_preserves_pix_and_avoids_reset() -> None:
    _app()
    loader = ThumbLoader()
    try:
        model = StudioLibraryModel(loader)
        rows = [
            {"id": 101, "work_id": "w1", "platform": "pixiv", "favorite": 0, "n_files": 2, "size": 1000},
            {"id": 102, "work_id": "w2", "platform": "pixiv", "favorite": 0, "n_files": 3, "size": 2000},
        ]
        assert model.sync_rows(rows) is True
        img = QImage(32, 32, QImage.Format_ARGB32)
        img.fill(0xFF336699)
        model._on_thumb_ready("101", img)
        assert "101" in model._pix and "101" in model._pix_loaded_at

        spy_reset = QSignalSpy(model.modelReset)
        spy_changed = QSignalSpy(model.dataChanged)
        updated = [
            {"id": 101, "work_id": "w1", "platform": "pixiv", "favorite": 1, "n_files": 2, "size": 1000},
            {"id": 102, "work_id": "w2", "platform": "pixiv", "favorite": 0, "n_files": 3, "size": 2000},
        ]
        assert model.sync_rows(updated) is False
        assert spy_reset.count() == 0
        assert spy_changed.count() == 1
        assert "101" in model._pix
    finally:
        loader.shutdown(wait_ms=200)
        # Keep reference until explicit delete
        assert QItemSelectionModel is not None
