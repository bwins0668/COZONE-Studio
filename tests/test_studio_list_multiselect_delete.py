"""Tests verifying multi-select and delete operations across all Studio list views and dialogs."""
from __future__ import annotations

import json
import time

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import QApplication, QStyleOptionViewItem

from tests import qt_helpers


@pytest.fixture(scope="module")
def app(request):
    return qt_helpers.qapp(request)


def _flush(app_inst: QApplication, ticks: int = 5) -> None:
    for _ in range(ticks):
        app_inst.processEvents()


def test_task_archive_delete_and_dialog(app, tmp_path, monkeypatch):
    from cozone.core import settings as S
    from cozone.gui import task_archive as TA

    monkeypatch.setattr(S, "app_dir", lambda: tmp_path)
    af = TA.archive_file()
    rows = [
        {"id": "t1", "archived_at": 100.0, "ended": 100.0, "status": "done", "spec": {"id": "t1", "platform": "baidu", "url": "https://pan.baidu.com/s/1demoA"}},
        {"id": "t2", "archived_at": 200.0, "ended": 200.0, "status": "done", "spec": {"id": "t2", "platform": "xunlei", "url": "https://pan.xunlei.com/s/demoB"}},
        {"id": "t3", "archived_at": 300.0, "ended": 300.0, "status": "failed", "spec": {"id": "t3", "platform": "quark", "url": "https://pan.quark.cn/s/demoC"}},
    ]
    af.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    loaded = TA.read_archive()
    assert len(loaded) == 3

    key2 = TA.archive_record_key(rows[1])
    assert TA.delete_archive_entries([key2]) == 1
    rem = TA.read_archive()
    assert [r["id"] for r in rem] == ["t3", "t1"]

    dlg = TA.ArchiveDialog()
    try:
        assert dlg.table.rowCount() == 2
        dlg.table.selectRow(0)
        assert dlg.delete_selected() == 1
        assert dlg.table.rowCount() == 1
    finally:
        dlg.close()
        dlg.deleteLater()
        _flush(app)

    assert TA.clear_archive() == 1
    assert TA.read_archive() == []


def test_studio_transfers_subscriptions_and_library_multiselect_delete(app, tmp_path, monkeypatch):
    from cozone.core import settings as S
    from cozone.core.models import TaskOptions, TaskSpec
    from cozone.core.scheduler import FAILED
    from cozone.gui import task_archive as TA
    from cozone.gui.studio.window import StudioWindow

    monkeypatch.setattr(S, "app_dir", lambda: tmp_path)
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    s = S.Settings(out_dir=str(tmp_path / "dl"))
    s.motion_mode = "reduced"
    s.check_updates = False
    s.health_probe = False

    win = StudioWindow(s)
    try:
        win.show()
        _flush(app)

        # --- 1. Transfers Queue: multi-select toggle, preserve on refresh, single & batch delete
        tp = win.page_transfers
        for u in (
            "https://pan.baidu.com/s/1demoOne?pwd=1111",
            "https://pan.xunlei.com/s/demoTwo?pwd=2222",
            "https://pan.quark.cn/s/demoThree",
        ):
            res = win.host.sched.admit(TaskSpec(url=u, platform="baidu", kind="single", out_dir=s.out_dir, options=TaskOptions()), intent_id="test")
            st = win.host.sched.tasks[res.task_id]
            st.status = FAILED
            st.ended = time.time()
        tp.refresh()
        assert tp.model.rowCount() == 3

        # Simulate real mouse press on row 0 and row 1 checkboxes (must toggle without clearing earlier row)
        for r_idx in (0, 1):
            idx = tp.model.index(r_idx, 0)
            rect = tp.list_view.visualRect(idx)
            opt = QStyleOptionViewItem()
            opt.rect = rect
            from PySide6.QtCore import QRectF
            chk_center = tp.delegate._check_rect(QRectF(rect).adjusted(6, 4, -6, -4)).center()
            ev = QMouseEvent(QEvent.Type.MouseButtonPress, chk_center, chk_center, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier)
            assert tp.delegate.editorEvent(ev, tp.model, opt, idx) is True
        assert len(tp._selected_tasks()) == 2
        assert not tp.bulk_bar.isHidden()

        # Selection survives refresh()
        tp.refresh()
        assert len(tp._selected_tasks()) == 2

        # Delete selected (2 rows), leaving 1
        tp._remove_selected()
        assert tp.model.rowCount() == 1

        # Simulate clicking the single-row '✕' delete icon on the remaining row
        idx0 = tp.model.index(0, 0)
        rect0 = tp.list_view.visualRect(idx0)
        from PySide6.QtCore import QRectF
        del_center = tp.delegate._del_rect(QRectF(rect0).adjusted(6, 4, -6, -4)).center()
        opt0 = QStyleOptionViewItem()
        opt0.rect = rect0
        tp.delegate.editorEvent(
            QMouseEvent(QEvent.Type.MouseButtonRelease, del_center, del_center, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier),
            tp.model, opt0, idx0,
        )
        assert tp.model.rowCount() == 0

        # --- 2. Transfers Archive tab: multi-select & delete / clear
        af = TA.archive_file()
        arch_rows = [
            {"id": "a1", "archived_at": 10.0, "ended": 10.0, "status": "done", "cur_name": "Demo1", "spec": {"id": "a1", "platform": "lanzou", "url": "https://wwa.lanzoum.com/1"}},
            {"id": "a2", "archived_at": 20.0, "ended": 20.0, "status": "done", "cur_name": "Demo2", "spec": {"id": "a2", "platform": "ctfile", "url": "https://url.ctfile.com/f/2"}},
        ]
        af.write_text("\n".join(json.dumps(r) for r in arch_rows) + "\n", encoding="utf-8")
        tp.switch_sub("archive")
        assert len(tp._arch_checks) == 2
        tp.arch_sel_all_cb.setChecked(True)
        tp._toggle_select_all_archive()
        assert len(tp._arch_selected_keys) == 2
        tp._delete_archive_keys([TA.archive_record_key(arch_rows[0])])
        assert len(tp._arch_checks) == 1
        win.host.clear_archive_records()
        tp.refresh_archive()
        assert len(tp._arch_checks) == 0

        # --- 3. Subscriptions Creators & Keywords: checkboxes, select-all, batch delete
        sp = win.page_subscriptions
        win.host.subs.add("https://space.bilibili.com/123456", name="UP甲")
        win.host.subs.add("https://space.bilibili.com/654321", name="UP乙")
        sp.refresh()
        assert len(sp._sub_checks) == 2
        sp.sub_sel_all_cb.setChecked(True)
        sp._toggle_select_all_subs()
        assert len(sp._sub_selected_keys) == 2
        sp._remove_sub_keys([next(iter(sp._sub_selected_keys))], confirm_multi=False)
        assert len(sp._sub_checks) == 1
        sp._remove_sub_keys(list(sp._sub_checks.keys()), confirm_multi=False)
        assert len(sp._sub_checks) == 0

        kw_store = sp._kw_store
        assert kw_store._dir == tmp_path
        w1, _ = kw_store.add_keyword("词条一")
        w2, _ = kw_store.add_keyword("词条二")
        sp.refresh_keywords()
        assert len(sp._kw_checks) == 2
        sp.kw_sel_all_cb.setChecked(True)
        sp._toggle_select_all_keywords()
        assert sp._kw_selected_ids == {w1.id, w2.id}
        sp._delete_selected_keywords()
        assert kw_store.load() == ()

        # --- 4. Bulk Batches tab: checkboxes & batch delete (pause queue so no live network runs)
        if win.host._bulk_store is not None:
            win.host.set_paused(True)
            txt_p = tmp_path / "bulk_demo.txt"
            txt_p.write_text("https://wwa.lanzoum.com/1demoA\nhttps://url.ctfile.com/f/demoB\n", encoding="utf-8")
            assert win.host.import_bulk_files([str(txt_p)]) == 1
            batches = win.host.bulk_batches()
            assert batches
            bid = batches[0]["id"]
            win.host.cancel_bulk_batch(bid)
            for t_end in (time.monotonic() + 2.0,):
                while time.monotonic() < t_end:
                    b0 = win.host._bulk_store.get_batch(bid)
                    if b0 and int(b0.get("claimed", 0) or 0) == 0:
                        break
                    _flush(app, 2)
                    time.sleep(0.02)
            tp.switch_sub("bulk")
            assert bid in tp._bulk_checks
            tp.bulk_sel_all_cb.setChecked(True)
            tp._toggle_select_all_bulk()
            assert bid in tp._bulk_selected_ids
            tp._clear_finished_bulk()
            assert tp._bulk_checks == {}

        # --- 5. Library: multi-select toggle, bulk bar & selection APIs
        lp = win.page_library
        lp.multi_select_btn.setChecked(True)
        assert not lp.bulk_bar.isHidden()
        lp.multi_select_btn.setChecked(False)
        assert lp.bulk_bar.isHidden()
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
        _flush(app)


def test_netdisk_search_and_media_capture_and_resource_search_multiselect_delete(app, tmp_path):
    from cozone.core.media_discovery import MediaCandidate
    from cozone.core.netdisk_search_models import NetdiskHit
    from cozone.core.netdisk_search_store import NetdiskSourceStore
    from cozone.core.resource_models import ResourceHit
    from cozone.gui.media_capture_dialog import MediaCaptureDialog
    from cozone.gui.resource_search_dialog import ResourceSearchWidget
    from cozone.gui.studio.netdisk_search_widget import NetdiskSearchWidget, NetdiskSourcesDialog

    # --- 1. NetdiskSearchWidget & NetdiskSourcesDialog
    store = NetdiskSourceStore(tmp_path)
    store.record_history("测试词")
    nw = NetdiskSearchWidget(store=store)
    try:
        nw._all_hits = [
            NetdiskHit(platform="lanzou", title="A", url="https://wwa.lanzoum.com/1", source_id="s1", source_name="S1"),
            NetdiskHit(platform="ctfile", title="B", url="https://url.ctfile.com/f/2", source_id="s1", source_name="S1"),
        ]
        nw._render_table()
        nw._select_all_rows()
        assert len(nw.selected_hits()) == 2
        assert "(2)" in nw.dl_btn.text()
        nw.table.clearSelection()
        nw.table.selectRow(0)
        nw._remove_selected_rows()
        assert len(nw._all_hits) == 1
        nw._clear_search_history()
        assert store.load_history() == ()
    finally:
        nw.shutdown()
        nw.deleteLater()
        _flush(app)

    src_dlg = NetdiskSourcesDialog(store)
    try:
        n0 = src_dlg.list_widget.count()
        assert n0 >= 2
        src_dlg.list_widget.item(0).setSelected(True)
        src_dlg.list_widget.item(1).setSelected(True)
        src_dlg._delete_current()
        assert src_dlg.list_widget.count() == n0 - 2
    finally:
        src_dlg.close()
        src_dlg.deleteLater()
        _flush(app)

    # --- 2. MediaCaptureDialog select_all & remove_checked
    mc = MediaCaptureDialog(browser_supported=False)
    try:
        mc.model.set_candidates([
            MediaCandidate(url="https://example.com/a.mp4", kind="video", title="A"),
            MediaCandidate(url="https://example.com/b.jpg", kind="image", title="B"),
        ])
        mc._refresh_results()
        mc.select_all_button.click()
        assert len(mc.model.selected()) == 2
        mc.remove_checked_button.click()
        assert len(mc.model.candidates) == 0
    finally:
        mc.close()
        mc.deleteLater()
        _flush(app)

    # --- 3. ResourceSearchWidget remove_selected
    rw = ResourceSearchWidget()
    try:
        rw.model.set_hits([
            ResourceHit(source_id="s", title="Item1", magnet="magnet:?xt=urn:btih:" + "a" * 40, size_bytes=100),
            ResourceHit(source_id="s", title="Item2", magnet="magnet:?xt=urn:btih:" + "b" * 40, size_bytes=200),
        ])
        rw.table.selectRow(0)
        rw.remove_selected()
        assert rw.model.rowCount() == 1
    finally:
        rw.close()
        rw.deleteLater()
        _flush(app)
