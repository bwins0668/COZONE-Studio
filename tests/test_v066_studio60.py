"""Studio 6.0 (P0-P5) regression suite: unified dialogs, vector MusicBar + Mini Pill, motion, Lightbox zoom/rate, presets, diagnostics & KPIs."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QGuiApplication, QImage
from PySide6.QtWidgets import QDialog, QLabel, QPushButton, QVBoxLayout

from cozone.core import settings as S
from cozone.core.aggregation_models import CatalogItem
from cozone.core.media_discovery import MediaCandidate
from cozone.core.models import TaskSpec
from cozone.core.scheduler import FAILED, NEED_LOGIN
from cozone.core.task_state import TaskState
from tests import qt_helpers


@pytest.fixture(scope="module")
def app(request):
    return qt_helpers.qapp(request)


def _flush(qapp, rounds: int = 4) -> None:
    for _ in range(rounds):
        qapp.processEvents()


def test_studio60_p0_p2_modal_headers_motion_and_stacked_toasts(app, tmp_path, monkeypatch):
    from cozone.gui import library_dialog as LD
    from cozone.gui.bt_files_dialog import BtFilesDialog
    from cozone.gui.library_organize import LibraryOrganizeDialog
    from cozone.gui.media_capabilities_dialog import MediaCapabilitiesDialog
    from cozone.gui.proxy_manager_dialog import ProxyManagerDialog
    from cozone.gui.studio import motion as M
    from cozone.gui.studio.theme import studio_theme
    from cozone.gui.studio.widgets import StudioDialogHeader, ToastBanner, polish_studio_dialog
    from cozone.gui.task_result_dialog import TaskResultDialog
    from cozone.gui.update_dialog import UpdateDialog
    from cozone.gui.youtube_subtitles_dialog import YouTubeSubtitlesDialog
    from cozone.gui.zlib_login_dialog import ZlibLoginDialog
    from cozone.core.torrent_meta import TorrentFile, TorrentInfo

    monkeypatch.setattr(S, "app_dir", lambda: tmp_path)
    monkeypatch.setattr(UpdateDialog, "check", lambda self: None)
    studio_theme.apply("obsidian", app=app, reduced_motion=False)

    # Check high-frequency dialogs share StudioDialogHeader with PlainText safety
    cap_dlg = MediaCapabilitiesDialog(capabilities=())
    try:
        headers = cap_dlg.findChildren(StudioDialogHeader)
        assert len(headers) == 1
        assert headers[0].title_lbl.textFormat() == Qt.PlainText
        assert all("&" not in lbl.text() for lbl in cap_dlg.findChildren(QLabel))
    finally:
        cap_dlg.close()
        cap_dlg.deleteLater()

    pm_dlg = ProxyManagerDialog()
    upd_dlg = UpdateDialog()
    yt_dlg = YouTubeSubtitlesDialog("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    zl_dlg = ZlibLoginDialog()
    info = TorrentInfo(
        name="TestPack",
        total=1024,
        files=[TorrentFile(path=("TestPack", "video.mp4"), size=1024)],
        piece_length=16384,
        private=False,
        trackers=[],
        btih="a" * 40,
        btmh="",
    )
    bt_dlg = BtFilesDialog(info, str(tmp_path), free_space_fn=lambda _p: (1024 * 1024 * 1024, 2 * 1024 * 1024 * 1024))
    tag_dlg = LD._TagDialog(1, ["a"], ["a", "b"])
    exp_dlg = LD._ExportDialog("1 项", str(tmp_path), True)
    dup_dlg = LD._DuplicatesDialog([], out_dir=str(tmp_path))
    del_dlg = LD._DeletedDialog(lambda: [])

    fake_sched = SimpleNamespace(_lock=SimpleNamespace(__enter__=lambda s: None, __exit__=lambda s, *a: None), tasks={})
    fake_ctrl = SimpleNamespace(
        result_ready=SimpleNamespace(connect=lambda *_a: None, disconnect=lambda *_a: None),
        cancel=lambda: None,
    )
    res_dlg = TaskResultDialog(fake_sched, fake_ctrl)

    fake_lib = SimpleNamespace(
        has_favorite=True,
        has_new=True,
        capture_scope=lambda **_k: None,
        close=lambda: None,
    )
    org_dlg = LibraryOrganizeDialog(fake_lib, rows=())

    dialogs = (pm_dlg, upd_dlg, yt_dlg, zl_dlg, bt_dlg, tag_dlg, exp_dlg, dup_dlg, del_dlg, res_dlg, org_dlg)
    try:
        for d in dialogs:
            headers = d.findChildren(StudioDialogHeader)
            assert len(headers) >= 1, type(d).__name__
            assert headers[0].title_lbl.textFormat() == Qt.PlainText
            assert headers[0].sub_lbl.textFormat() == Qt.PlainText
    finally:
        pm_dlg.shutdown()
        res_dlg.close()
        org_dlg.close()
        for d in dialogs:
            d.close()
            d.deleteLater()
        _flush(app)

    # Motion reveal filter + opacity restore
    M.set_force_motion_for_tests(True)
    host_dlg = QDialog()
    try:
        lay = QVBoxLayout(host_dlg)
        polish_studio_dialog(host_dlg, lay, "动效测试弹窗", "验证非阻塞淡入与关闭恢复")
        host_dlg.show()
        _flush(app)
        assert getattr(host_dlg, "_og_dialog_motion", None) is not None
        assert getattr(host_dlg, "_og_prop_anims", None) is not None
        host_dlg.hide()
        assert host_dlg.windowOpacity() >= 0.99
    finally:
        M.set_force_motion_for_tests(False)
        host_dlg.close()
        host_dlg.deleteLater()

    # Toast stack queues up to MAX_VISIBLE=3 with PlainText safety & semantic level
    toast_host = QDialog()
    toast_host.resize(800, 500)
    toast = ToastBanner(toast_host)
    try:
        toast.flash("<b>第1条</b>", duration_ms=5000, level="info")
        toast.flash("第2条警告", duration_ms=5000, level="warn")
        toast.flash("第3条错误", duration_ms=5000, level="err")
        toast.flash("第4条成功", duration_ms=5000, level="ok")
        _flush(app)
        assert toast.active_count == 3
        assert toast._items[-1].label.textFormat() == Qt.PlainText
        assert toast._items[-1].property("level") == "ok"
    finally:
        toast_host.close()
        toast_host.deleteLater()
        _flush(app)


def test_studio60_p1_vector_music_player_and_global_mini_pill(app, tmp_path, monkeypatch):
    from cozone.gui.music_player import MusicPlayerBar
    from cozone.gui.studio.window import StudioWindow

    monkeypatch.setattr(S, "app_dir", lambda: tmp_path)
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    s = S.Settings(out_dir=str(tmp_path / "dl"))
    s.theme = "obsidian"
    s.check_updates = False
    s.health_probe = False
    s.minimize_to_tray = False

    win = StudioWindow(s)
    try:
        win.resize(1240, 780)
        win.show()
        _flush(app)
        assert win.mini_player.isHidden()

        win.switch_page("discover")
        win.page_discover.ensure_tab("music")
        _flush(app, 6)
        ws = win.page_discover.music_workspace()
        assert ws is not None
        bar: MusicPlayerBar = ws.player
        for btn in (bar.btn_prev, bar.btn_play, bar.btn_next, bar.btn_mute, bar.btn_mode):
            assert not btn.icon().isNull()

        mode0 = bar.cycle_mode()
        assert mode0 == "one" and "单曲" in bar.btn_mode.text()

        song = CatalogItem("qing_wy", "s1", "music", "夜曲 · Studio测试", creators=("周杰伦",), album="十一月的萧邦")
        bar.show_item(song, "高品 320k")
        _flush(app)
        title, _sub, _playing, has_track = bar.mini_state()
        assert has_track and "夜曲" in title
        # Still hidden while looking directly at Discover Music
        assert win.mini_player.isHidden()

        # Navigate away -> Mini-Now-Playing pill appears in NavRail
        win.switch_page("transfers")
        _flush(app)
        assert not win.mini_player.isHidden()
        assert "夜曲" in win.mini_player.title_lbl.text()

        # Collapsed NavRail keeps Mini-Now-Playing compact
        win._set_rail_collapsed(True)
        _flush(app)
        assert win.mini_player.words_hidden if hasattr(win.mini_player, "words_hidden") else win.mini_player._words.isHidden()
        win._set_rail_collapsed(False)
        _flush(app)

        # Clicking jump navigates back cleanly to Music and hides mini pill
        win.mini_player.jump_requested.emit()
        _flush(app)
        assert win._current_workspace == "music"
        assert win._current_page == "music_discover"
        assert win.mini_player.isHidden()
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
        _flush(app, 6)
        qt_helpers.flush_deferred_deletes()


def test_studio60_p3_lightbox_zoom_pan_copy_and_media_rate(app, tmp_path):
    from cozone.gui.studio.page_library import LightboxOverlay

    img_path = tmp_path / "hi_res_sample.png"
    img = QImage(900, 600, QImage.Format_RGB32)
    img.fill(QColor("#3b82f6"))
    assert img.save(str(img_path))

    lb = LightboxOverlay()
    try:
        lb.resize(980, 680)
        lb.show()
        row = {"id": 1, "platform": "x", "work_id": "w1", "author": "Tester", "caption": "zoom test", "tags": ""}
        lb.show_row(row, [{"path": str(img_path)}], has_prev=False, has_next=False)
        _flush(app)
        assert lb.preview_lbl.has_image
        assert lb.zoom_reset_btn.text() == "适应"
        assert not lb.copy_img_btn.isHidden()

        lb.preview_lbl.set_zoom(1.75)
        _flush(app)
        assert lb.zoom_reset_btn.text() == "175%"

        lb._toggle_1to1_zoom()
        _flush(app)
        assert lb.preview_lbl.zoom_factor == pytest.approx(1.0, abs=0.05)

        lb._copy_current_image()
        assert not QGuiApplication.clipboard().pixmap().isNull()

        # Verify media speed cycle integrates with _mp.setPlaybackRate cleanly
        rates = []
        lb._mp = SimpleNamespace(setPlaybackRate=lambda r: rates.append(r))
        assert lb._rate_btn.text() == "1x"
        lb._cycle_media_rate()
        lb._cycle_media_rate()
        assert rates == [1.25, 1.5]
        assert lb._rate_btn.text() == "1.5x"
    finally:
        lb.close()
        lb.deleteLater()
        _flush(app)


def test_studio60_p4_p5_capture_sniff_transfers_and_subscriptions(app, tmp_path, monkeypatch):
    from cozone.gui.media_capture_dialog import MediaCaptureDialog
    from cozone.gui.studio.window import StudioWindow

    monkeypatch.setattr(S, "app_dir", lambda: tmp_path)
    monkeypatch.setenv("OG_DISABLE_BRIDGE", "1")
    s = S.Settings(out_dir=str(tmp_path / "dl"))
    s.theme = "obsidian"
    s.check_updates = False
    s.health_probe = False
    s.minimize_to_tray = False

    win = StudioWindow(s)
    try:
        win.resize(1240, 780)
        win.show()
        _flush(app)

        # P4a: Capture presets + recent refill history
        cp = win.page_capture
        cp._apply_preset("audio")
        assert cp.pill_aud.isChecked() and not cp.pill_vid.isChecked()
        cp._apply_preset("docs")
        assert cp.pill_doc.isChecked() and cp.pill_cap.isChecked()
        cp._apply_preset("hd")
        assert cp.pill_vid.isChecked() and not cp.pill_aud.isChecked()

        cp._record_recent_input("https://www.bilibili.com/video/BV1xx411c7mD")
        _flush(app)
        assert "1" in cp.recent_toggle_btn.text() and cp.recent_toggle_btn.isEnabled()
        cp._refill_recent("https://www.bilibili.com/video/BV1xx411c7mD")
        assert "BV1xx411c7mD" in cp.link_edit.toPlainText()

        # P4b: MediaCaptureDialog embedded dock + semantic foreground color
        dlg = MediaCaptureDialog(embedded_in_sniff=True)
        try:
            assert dlg._action_dock is not None
            assert dlg._action_dock.objectName() == "studioFloatingDock"
            c1 = MediaCandidate("https://cdn.example.com/demo.mp4", "video", title="Demo HD")
            dlg.model.set_candidates((c1,))
            assert isinstance(dlg.model.data(dlg.model.index(0, 1), Qt.ForegroundRole), QColor)
            dlg.model.select_available()
            _flush(app)
            assert "(1)" in dlg.download_button.text()
        finally:
            dlg.close()
            dlg.deleteLater()

        # P5a: Transfers smart diagnostic recovery banner
        tp = win.page_transfers
        assert tp.diag_banner.isHidden()
        dl = str(tmp_path / "dl")
        t_auth = TaskState(spec=TaskSpec(url="https://www.xiaohongshu.com/explore/1", platform="xiaohongshu", kind="single", out_dir=dl, id="a1"), status=NEED_LOGIN)
        t_dead = TaskState(spec=TaskSpec(url="https://pan.quark.cn/s/dead1", platform="quark", kind="single", out_dir=dl, id="d1"), status=FAILED, cur_name="测试资料合集", message="分享已失效")
        t_retry = TaskState(spec=TaskSpec(url="https://www.youtube.com/watch?v=x", platform="youtube", kind="single", out_dir=dl, id="r1"), status=FAILED, message="timeout")
        win.host.sched.tasks = {"a1": t_auth, "d1": t_dead, "r1": t_retry}
        tp.refresh()
        _flush(app)
        assert not tp.diag_banner.isHidden()
        cta_texts = [b.text() for b in tp.diag_banner.findChildren(QPushButton)]
        assert any("刷新登录" in txt for txt in cta_texts)
        assert any("替代源" in txt for txt in cta_texts)
        assert any("重试 1 项" in txt for txt in cta_texts)

        win.host.sched.tasks = {}
        tp.refresh()
        _flush(app)
        assert tp.diag_banner.isHidden()

        # P5b: Subscriptions KPI cards live refresh
        sp = win.page_subscriptions
        win.host.subs.add("https://space.bilibili.com/12345")
        sp._kw_store.add_keyword("PotPlayer")
        sp.refresh()
        _flush(app)
        assert "1 订阅" in sp.kpi_total.value_lbl.text()
        assert "1 条关键词" in sp.kpi_total.note_lbl.text()
    finally:
        win.shutdown()
        win.close()
        win.deleteLater()
        _flush(app, 6)
        qt_helpers.flush_deferred_deletes()
