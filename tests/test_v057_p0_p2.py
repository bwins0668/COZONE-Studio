"""Comprehensive tests for OmniGrab v0.57.0 (Directions 1-4 / P0-P2)."""
from __future__ import annotations

import time
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from cozone import __version__
from cozone.core.bt_source_health import SourceCircuitBreaker, apply_probe_selection, probe_bt_sources
from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.netdisk_preview import SharePreview, filter_selected_files, list_share_files
from cozone.core.netdisk_search_models import NetdiskSource
from cozone.core.netdisk_search_store import NetdiskSourceStore
from cozone.core.resource_models import ResourceSource, source_id
from cozone.core.scheduler import FAILED, TaskState
from cozone.core.settings import Settings, tasks_file
from cozone.engines.netdisk import NetdiskFile, NetdiskSession
from cozone.gui.resource_sources_dialog import ResourceSourcesDialog
from cozone.gui.studio.netdisk_search_widget import NetdiskSourcesDialog
from cozone.gui.studio.page_transfers import _primary_action_info
from cozone.gui.studio.share_picker_dialog import ShareFilePickerDialog
from cozone.gui.studio.widgets import EmptyState
from cozone.gui.studio.window import StudioWindow
from tests import qt_helpers


@pytest.fixture(scope="module")
def app(request):
    return qt_helpers.qapp(request)


def _flush(app_inst: QApplication, ticks: int = 4) -> None:
    for _ in range(ticks):
        app_inst.processEvents()


def test_v057_version_and_bt_probe_circuit_breaker(tmp_path: Path):
    assert tuple(int(x) for x in __version__.split(".")[:2]) >= (0, 57)

    s_ok = ResourceSource(id=source_id("FastBT"), name="FastBT", search_url="https://fast.example/s/{keyword}", enabled=False, needs_proxy=False)
    s_bad = ResourceSource(id=source_id("BlockedBT"), name="BlockedBT", search_url="https://blocked.example/s/{keyword}", enabled=True, needs_proxy=False)
    s_proxy = ResourceSource(id=source_id("ProxyBT"), name="ProxyBT", search_url="https://proxy.example/s/{keyword}", enabled=True, needs_proxy=True)

    def _fake_probe(url: str, timeout: float):
        if "fast.example" in url:
            return True, 200, 85, ""
        return False, 0, 4000, "timeout"

    res = probe_bt_sources([s_ok, s_bad, s_proxy], fetcher=_fake_probe)
    assert res[s_ok.id]["ok"] is True and res[s_bad.id]["ok"] is False and res[s_proxy.id]["error"] == "needs_proxy"

    updated, en_n, dis_n = apply_probe_selection([s_ok, s_bad, s_proxy], res)
    assert en_n == 1 and dis_n == 2
    by_id = {s.id: s for s in updated}
    assert by_id[s_ok.id].enabled is True and by_id[s_bad.id].enabled is False

    # Circuit breaker: 3 consecutive failures -> 24h cooldown -> filter_active disables it silently
    cb = SourceCircuitBreaker(tmp_path, fail_threshold=3, cooldown_seconds=3600)
    t0 = 1000.0
    assert cb.record_failure(s_bad.id, "timeout", now=t0) is False
    assert cb.record_failure(s_bad.id, "timeout", now=t0 + 1) is False
    assert cb.record_failure(s_bad.id, "timeout", now=t0 + 2) is True
    assert cb.is_cooled_down(s_bad.id, now=t0 + 10) is True
    filtered, skipped = cb.filter_active([s_bad], now=t0 + 10)
    assert skipped == 1 and filtered[0].enabled is False
    cb.record_success(s_bad.id)
    assert cb.is_cooled_down(s_bad.id, now=t0 + 20) is False


def test_netdisk_preview_and_selected_fids_filtering():
    class _FakeResolver:
        def open_session(self, url, pwd):
            return NetdiskSession(platform="baidu", share_id="abc", title="测试文件夹", pwd=pwd, root_id="/", state={})

        def list(self, sess, dir_id=""):
            if dir_id == "":
                return [
                    NetdiskFile(fid="/sub", name="sub", size=0, is_dir=True),
                    NetdiskFile(fid="f1", name="small.zip", size=1024, is_dir=False, token="f1"),
                ]
            return [NetdiskFile(fid="f2", name="huge.iso", size=5 * 1024**3, is_dir=False, token="f2")]

    preview = list_share_files(
        "https://pan.baidu.com/s/1abc123456",
        "1234",
        resolver_factory=lambda plat, u, http: _FakeResolver(),
    )
    assert preview.platform == "baidu" and preview.title == "测试文件夹"
    assert len(preview.files) == 2

    spec = TaskSpec(url="https://pan.baidu.com/s/1abc123456", platform="baidu", kind="single", out_dir=".")
    spec.options = TaskOptions(media={"selected_fids": ["f1"]})
    picked = filter_selected_files(preview.files, spec)
    assert [f.fid for f in picked] == ["f1"]


def test_studio_v057_takeover_picker_clipboard_bar_and_dialogs(app, tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    out = tmp_path / "downloads"
    out.mkdir(parents=True, exist_ok=True)
    tf = tasks_file()
    if tf.exists():
        tf.unlink(missing_ok=True)
    s = Settings.load()
    s.out_dir = str(out)
    s.theme = "dark"
    s.check_updates = False
    s.watch_clipboard = False
    s.minimize_to_tray = False
    s.restore_tasks = False

    w = StudioWindow(s)
    w.host.set_paused(True)
    w.show()
    _flush(app)
    try:
        # 1. Direction 1: Browser download takeover directly admits into transfer queue
        w.page_sniff._on_browser_download_takeover({
            "url": "https://cdn.example.com/files/tool.zip",
            "filename": "tool.zip",
            "mime": "application/zip",
            "referer": "https://url00.ctfile.com/f/1-2-3",
            "total_bytes": 1048576,
        })
        _flush(app)
        assert w._current_page == "transfers"
        assert any("tool.zip" in (t.spec.url or "") for t in w.sched.tasks.values())

        # Verify failed netdisk/ctfile task offers "工坊接管" primary CTA
        st_fail = TaskState(
            spec=TaskSpec(url="https://url00.ctfile.com/f/1-2-3", platform="ctfile", kind="single", out_dir=str(out)),
            status=FAILED,
            message="该城通文件超出免费普通通道限制，请改用浏览器普通下载",
        )
        assert _primary_action_info(st_fail) == ("sniff_takeover", "网页嗅探")

        # 2. Direction 2: ShareFilePickerDialog loads preview & selects specific files
        fake_preview = SharePreview(
            platform="ctfile",
            title="城通合集",
            url="https://url00.ctfile.com/d/1-2-3",
            files=(
                NetdiskFile(fid="a1", name="doc1.pdf", size=2048, is_dir=False),
                NetdiskFile(fid="a2", name="big.bin", size=9999999, is_dir=False),
            ),
            total_bytes=10002047,
        )
        picker = ShareFilePickerDialog(
            fake_preview.url,
            parent=w,
            preview_fn=lambda u, p, **kw: fake_preview,
        )
        for _ in range(60):
            time.sleep(0.02)
            _flush(app, 2)
            if picker.table.rowCount() == 2:
                break
        assert picker.table.rowCount() == 2
        assert picker.selected_fids() == ["a1", "a2"]
        picker.close()
        picker.deleteLater()

        # CapturePage shows pick_files_btn for single ctfile share & passes selected_fids
        w.switch_page("capture")
        w.page_capture.link_edit.setPlainText("https://url00.ctfile.com/f/12345-67890-abcdef")
        w.page_capture._refresh_analysis()
        assert not w.page_capture.pick_files_btn.isHidden()
        w.page_capture._picked_fids = ["a1"]
        w.page_capture.submit_capture()
        _flush(app)
        ct_tasks = [t for t in w.sched.tasks.values() if t.spec.platform == "ctfile"]
        assert ct_tasks and ct_tasks[0].spec.options.media.get("selected_fids") == ["a1"]

        # 3. Direction 3: ResourceSourcesDialog has probe_btn & NetdiskSourcesDialog has test_conn_btn
        rs = ResourceSourcesDialog((), w)
        assert hasattr(rs, "probe_btn")
        rs.close()
        rs.deleteLater()

        store = NetdiskSourceStore(tmp_path)
        store.save([NetdiskSource(id="ps1", name="PS", kind="pansou_api", endpoint="http://127.0.0.1:8888/api/search")])
        ns = NetdiskSourcesDialog(store, w)
        assert hasattr(ns, "test_conn_btn")
        ns.close()
        ns.deleteLater()

        # 4. Direction 4: ClipboardBar offers non-modal download & file pick; EmptyState renders cleanly
        assert w.offer_clipboard_text("https://wwm.lanzn.com/iClipTest9") is True
        assert w.clip_bar.isVisible() and not w.clip_bar.pick_btn.isHidden()
        w.clip_bar.dismiss()
        assert not w.clip_bar.isVisible()

        es = EmptyState("暂无任务", "粘贴链接即可开始", action_text="去投喂", parent=w)
        assert es.action_btn is not None
        es.deleteLater()
        _flush(app)
    finally:
        w.shutdown()
        w.close()
        w.deleteLater()
        _flush(app, 6)
        qt_helpers.flush_deferred_deletes()
