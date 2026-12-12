"""Contract tests for Studio 8.0 Wave 3 P6: Split Inspector, Inline Code Bubble, Semantic Palette & Preadmit."""
from __future__ import annotations

from PySide6.QtWidgets import QApplication

from cozone.core.models import TaskSpec
from cozone.core.scheduler import NEED_VERIFY, QUEUED, TaskState
from cozone.core.settings import Settings
from cozone.gui.studio.engine_host import StudioHost
from cozone.gui.studio.page_control_center import ControlCenterPage
from cozone.gui.studio.page_transfers import TransfersPage
from cozone.gui.studio.widgets import StudioCard
from cozone.gui.studio.window import StudioWindow


def _app():
    return QApplication.instance() or QApplication([])


def test_p6_transfers_split_inspector_and_inline_code_bubble(tmp_path, monkeypatch) -> None:
    app = _app()
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    s = Settings(out_dir=str(tmp_path / "dl"), auto_update_kernel=False, motion_mode="reduced")
    host = StudioHost(s)
    host.set_paused(True)
    try:
        st = TaskState(
            spec=TaskSpec(url="https://pan.quark.cn/s/abc123", platform="quark", kind="single", out_dir=s.out_dir),
            status=NEED_VERIFY,
            cur_name="StudioArchive.zip",
        )
        host.sched.restore(st)
        page = TransfersPage(host)
        emitted = []
        page.inspect_requested.connect(lambda title, panel: emitted.append((title, panel)))
        page.resize(1320, 760)
        page.show()
        app.processEvents()

        # Wide view (>=1240px) opens right split inspector without blocking drawer
        page.open_inspector(st)
        app.processEvents()
        assert page.split_inspector.isVisible()
        assert not emitted

        # Shrinking below 1240px auto-collapses split inspector; open_inspector falls back to inspect_requested
        page.resize(980, 760)
        app.processEvents()
        assert not page.split_inspector.isVisible()
        page.open_inspector(st)
        assert len(emitted) == 1
        for _t, p in emitted:
            p.deleteLater()

        # Non-modal inline code bubble opens on action 'code' & retries with entered password
        page._on_row_action(st, "code")
        assert page.inline_code_bar.isVisible()
        page.inline_code_edit.setText("xk99")
        page._submit_inline_code()
        assert not page.inline_code_bar.isVisible()
        assert "pwd=xk99" in st.spec.url
        assert st.status == QUEUED

        page.shutdown()
        page.close()
        page.deleteLater()
    finally:
        host.shutdown()


def test_p6_semantic_palette_and_preadmit_health(tmp_path, monkeypatch) -> None:
    app = _app()
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    s = Settings(out_dir=str(tmp_path / "dl"), auto_update_kernel=False, motion_mode="reduced")
    w = StudioWindow(s)
    w.host.set_paused(True)
    w.show()
    app.processEvents()
    try:
        st = TaskState(
            spec=TaskSpec(url="https://www.bilibili.com/video/BV1p6test01", platform="bilibili", kind="single", out_dir=s.out_dir),
            status=QUEUED,
            cur_name="BiliSampleDemo",
        )
        w.sched.restore(st)

        # Command palette uncaps >9 entries and supports semantic prefixes
        w.cmd_palette._rebuild("")
        assert len(w.cmd_palette._entries) > 9

        w.cmd_palette._rebuild("@BiliSample")
        assert any("@ 任务" in lbl for lbl, _h, _fn in w.cmd_palette._entries)

        w.cmd_palette._rebuild("!网络")
        assert any("! 设置" in lbl for lbl, _h, _fn in w.cmd_palette._entries)

        w.cmd_palette._rebuild("?bilibili")
        assert any("? 平台" in lbl for lbl, _h, _fn in w.cmd_palette._entries)

        # Pre-admission health check detects queued link immediately offline
        w.switch_workspace("grab")
        app.processEvents()
        w.page_capture.link_edit.setPlainText("https://www.bilibili.com/video/BV1p6test01")
        w.page_capture._refresh_analysis()
        assert w.page_capture.preadmit_badge.isVisible()
        assert "队列已有" in w.page_capture.preadmit_badge.text()

        # Paused platform check supersedes when platform paused
        w.sched.pause_platform("bilibili")
        w.page_capture._refresh_analysis()
        assert "平台已暂停" in w.page_capture.preadmit_badge.text()

        app.processEvents()
    finally:
        w.shutdown()
        w.close()
        w.deleteLater()


def test_p6_control_center_search_highlight_and_reset_defaults(tmp_path, monkeypatch) -> None:
    _app()
    monkeypatch.setenv("OG_SKIP_UPDATE_CHECK", "1")
    s = Settings(out_dir=str(tmp_path / "dl"), max_tasks=11, auto_update_kernel=False, motion_mode="reduced")
    host = StudioHost(s)
    try:
        ctrl = ControlCenterPage(host)
        ctrl._on_search("代理")
        cards = [c for page in ctrl._section_pages.values() for c in page.findChildren(StudioCard)]
        assert any(bool(c.property("search_hit")) for c in cards)

        ctrl._on_search("")
        assert not any(bool(c.property("search_hit")) for c in cards)

        assert ctrl.reset_to_defaults(confirm=False) is True
        assert ctrl._draft.out_dir == str(tmp_path / "dl")
        assert ctrl._draft.max_tasks != 11
        assert ctrl._host.s.out_dir == str(tmp_path / "dl")
        assert ctrl._host.s.max_tasks == 11
        assert ctrl._dirty is True
        ctrl.close()
        ctrl.deleteLater()
    finally:
        host.shutdown()
