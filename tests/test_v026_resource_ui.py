"""Real Qt workbench checks in owned, normally-exiting isolated child processes.

The parent imports neither Qt nor OmniGrab. Six profile/temp variables are set
before child imports; no dependencies are installed and no user Programs run.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _process_gui_events(app):
    """Mirror exec's GUI-thread retirement while using a bounded local test loop.

    Qt's processEvents documentation requires this explicit DeferredDelete
    delivery for local loops that never enter exec(). No GC setting is changed.
    """
    from PySide6.QtCore import QCoreApplication, QEvent

    app.processEvents()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def test_resource_ui_pump_finalizes_qt_before_background_gc(og_tmp):
    """A real child keeps automatic GC on and collects a retired widget on a QThread."""
    home = og_tmp / "qt-gc-child"
    home.mkdir()
    roaming, local, temporary = home / "roaming", home / "local", home / "tmp"
    for path in (roaming, local, temporary):
        path.mkdir()
    env = dict(os.environ, USERPROFILE=str(home), HOME=str(home), APPDATA=str(roaming),
               LOCALAPPDATA=str(local), TEMP=str(temporary), TMP=str(temporary), TMPDIR=str(temporary),
               QT_QPA_PLATFORM="offscreen",
               PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1", OG_BT_LOOPBACK="1")
    env["HOMEDRIVE"], env["HOMEPATH"] = os.path.splitdrive(str(home))
    code = r'''
import gc, json, runpy, sys, threading, weakref
from pathlib import Path
sys.path.insert(0, sys.argv[1])
namespace = runpy.run_path(sys.argv[2], run_name="qt_gc_fixture")
home = Path(sys.argv[3])
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtWidgets import QApplication, QDialog, QLabel, QVBoxLayout
from shiboken6 import isValid
from cozone.gui.qthreads import FnWorker
assert gc.isenabled(), "standalone Qt child must exercise normal automatic GC"
app = QApplication([])
main = threading.get_ident()
destroyed, collected = [], []
def gone(*args):
    destroyed.append(threading.get_ident())
def observe(phase, info):
    if phase == "start":
        collected.append(threading.get_ident())
gc.callbacks.append(observe)
dialog = QDialog()
dialog.cycle = dialog
layout = QVBoxLayout(dialog)
label = QLabel("retired cyclic widget")
layout.addWidget(label)
dialog.destroyed.connect(gone, Qt.DirectConnection)
reference = weakref.ref(dialog)
dialog.deleteLater()
namespace["_process_gui_events"](app)
alive_before_worker = isValid(dialog)
dialog = layout = label = None
worker_threads = []
def work(stop):
    worker_threads.append(threading.get_ident())
    gc.collect()
worker = FnWorker(work, abandon=False)
worker.start()
assert worker.wait(5000)
record = dict(automatic_gc_enabled=gc.isenabled(), main_thread=main, worker_threads=worker_threads,
              gc_threads=collected, destroyed_threads=destroyed, native_alive_before_worker=alive_before_worker,
              wrapper_collected=reference() is None)
(home / "qt-gc.json").write_text(json.dumps(record, indent=2), "utf8")
gc.callbacks.remove(observe)
try:
    assert not alive_before_worker, record
    assert destroyed == [main], record
    assert worker_threads and worker_threads[0] != main and worker_threads[0] in collected, record
    assert reference() is None, record
finally:
    worker.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
'''
    result = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-X", "faulthandler", "-c", code,
                             str(ROOT), str(Path(__file__).resolve()), str(home)],
                            cwd=ROOT, env=env, capture_output=True, timeout=15)
    (home / "stdout.log").write_bytes(result.stdout)
    (home / "stderr.log").write_bytes(result.stderr)
    if result.returncode:
        retained = _retain_ui_failure(home, og_tmp.parent)
        if (home / "qt-gc.json").is_file():
            (retained / "qt-gc.json").write_bytes((home / "qt-gc.json").read_bytes())
    assert result.returncode == 0, result.stdout.decode("utf8", "replace") + result.stderr.decode("utf8", "replace")


def _child_checkpoint(home, phase, appearance, scale):
    """Small, child-owned metadata only; no profile/cache contents are inspected."""
    info = dict(pid=os.getpid(), executable=sys.executable, python=sys.version,
                appearance=appearance, scale=scale, phase=phase, at=time.time())
    (home / "child-info.json").write_text(json.dumps(info, ensure_ascii=False) + "\n", "utf8")
    with (home / "child-phases.jsonl").open("a", encoding="utf8") as stream:
        stream.write(json.dumps(info, ensure_ascii=False) + "\n")
        stream.flush()


def _retain_ui_failure(home, parent):
    """Retain four explicit metadata files beyond the per-case fixture lifetime."""
    import shutil
    import tempfile

    retained = Path(tempfile.mkdtemp(prefix="v026-resource-ui-failure-", dir=parent))
    for name in ("stdout.log", "stderr.log", "child-info.json", "child-phases.jsonl"):
        source = home / name
        if source.is_file():
            shutil.copyfile(source, retained / name)
    return retained


@pytest.mark.parametrize("appearance,scale", [("light", "1"), ("dark", "1"),
                                              ("light", "1.5"), ("dark", "1.5")])
def test_resource_workbench_real_qt_isolated(og_tmp, appearance, scale):
    base = Path(os.environ["OG_V026_UI_EVIDENCE_DIR"]) if os.environ.get("OG_V026_UI_EVIDENCE_DIR") else og_tmp
    home = base / f"resource-ui-{appearance}-{scale}"
    home.mkdir(parents=True, exist_ok=False)
    roaming, local, temporary = home / "roaming", home / "local", home / "tmp"
    for directory in (roaming, local, temporary):
        directory.mkdir()
    env = dict(os.environ, USERPROFILE=str(home), HOME=str(home), APPDATA=str(roaming),
        LOCALAPPDATA=str(local), TEMP=str(temporary), TMP=str(temporary), TMPDIR=str(temporary),
        QT_QPA_PLATFORM="offscreen",
        QT_SCALE_FACTOR=scale, QT_SCALE_FACTOR_ROUNDING_POLICY="PassThrough",
        PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1", OG_BT_LOOPBACK="1", OG_VISITOR="0",
        HTTP_PROXY="", HTTPS_PROXY="", ALL_PROXY="", NO_PROXY="localhost,127.0.0.1,::1")
    drive, tail = os.path.splitdrive(str(home))
    env.update(HOMEDRIVE=drive, HOMEPATH=tail)
    for key in ("QT_SCREEN_SCALE_FACTORS", "QT_DEVICE_PIXEL_RATIO", "QT_AUTO_SCREEN_SCALE_FACTOR", "QT_FONT_DPI"):
        env.pop(key, None)
    code = "import runpy,sys; sys.path.insert(0,sys.argv[1]); runpy.run_path(sys.argv[2],run_name='__main__')"
    try:
        result = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-X", "faulthandler", "-c", code,
            str(ROOT), str(Path(__file__).resolve()), str(home), appearance, scale],
            cwd=ROOT, env=env, capture_output=True, timeout=60)
        (home / "stdout.log").write_bytes(result.stdout)
        (home / "stderr.log").write_bytes(result.stderr)
        assert result.returncode == 0, result.stdout.decode("utf8", "replace") + result.stderr.decode("utf8", "replace")
        report = json.loads((home / "ui-report.json").read_text("utf8"))
        assert report["ok"] and report["catalog"] == 35
        assert report["legacy_catalog"] == 28 and report["additional_catalog"] == 7
        assert report["dpr"] == float(scale) and report["theme"] == appearance
        assert report["event_loop_exit"] == 0 and report["forbidden_attempts"] == []
        assert report["shutdown_once"] and report["selection_stable"] and report["right_click_target"]
        assert report["regex_heartbeat_ticks"] >= 20 and report["regex_refilter_network_requests"] == 1
        assert len(report["regex_processes"]) >= 5 and all(p["exit_code"] is not None for p in report["regex_processes"])
        assert report["parse_processes"] and all(p["exit_code"] == 0 and p["handle_closed"]
                                                   for p in report["parse_processes"])
        details = report["detail_resolution"]
        assert details["source_links_only"] and details["completed_readings"] == 3
        assert details["explicit_multi_only"] and details["merged_logical_keys"] == 2
        assert details["foreign_blocked"] and details["late_cancelled"]
        assert details["close_waited_for_owned_call"] and report["removed_bt_apis_absent"]
        assert report["browser_capability"] == dict(dynamic_sources=4, full_checkable=True, lite_blocked=True,
                                                    unknown_blocked=True, source_spec_only=True)
        sync = report["catalog_sync"]
        assert sync["explicit_only"] and sync["preview_confirmed"] and sync["post_confirmation_saves"] == 1
        assert sync["late_rejected"] and sync["actual_completion"] and sync["private_fields_ignored"]
        assert set(report["six_env"]) == {"USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP"}
        assert (home / "720x480.png").is_file()
    except BaseException as error:
        if isinstance(error, subprocess.TimeoutExpired):
            (home / "stdout.log").write_bytes(error.stdout or b"")
            (home / "stderr.log").write_bytes(error.stderr or b"")
        try:
            retained = _retain_ui_failure(home, og_tmp.parent)
            error.add_note(f"UI child failure metadata retained at {retained}")
        except Exception as retention_error:
            error.add_note(f"UI child metadata retention failed: {retention_error!r}")
        raise


def _exercise(home, appearance, scale):
    # Every import of application or Qt code is below this isolation assertion.
    for key in ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP"):
        assert Path(os.environ[key]).resolve().is_relative_to(home.resolve()), (key, os.environ[key])
    import socket
    import threading
    import time
    from importlib.abc import MetaPathFinder
    from dataclasses import replace
    forbidden_modules = ("libtorrent", "cozone.core.resource_bt", "cozone.engines.bt_engine",
                         "cozone.engines.bt_session", "cozone.engines.bt_storage")
    native_attempts = []
    class RejectBtImports(MetaPathFinder):
        def find_spec(self, fullname, path=None, target=None):
            if any(fullname == name or fullname.startswith(name + ".") for name in forbidden_modules):
                native_attempts.append(fullname)
                raise AssertionError("search-only resource UI attempted a BT import: " + fullname)
    assert not any(name in sys.modules for name in forbidden_modules)
    sys.meta_path.insert(0, RejectBtImports())
    from PySide6.QtCore import QCoreApplication, QEvent, QItemSelectionModel, QObject, QPersistentModelIndex, QTimer, Qt, Signal
    from PySide6.QtGui import QPalette
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QLineEdit, QMenu, QPlainTextEdit
    from cozone.core.resource_models import ApiMapping, FetchResponse, ResourceHit, ResourceSource, SearchOptions, SearchPage
    from cozone.core.resource_rules import load_additional_catalog, load_builtin_catalog, load_legacy_builtin_catalog
    from cozone.gui.resource_search_dialog import ResourceSearchWidget
    from cozone.gui.resource_search_model import KEY_ROLE, ResourceSearchModel
    from cozone.gui.resource_sources_dialog import ResourceSourcesDialog, ResourceSourcesModel, unsupported_reason
    from cozone.gui.resource_search_controller import ResourceSearchController
    # This child verifies the retirement-era search-only surface; the revival
    # surface is covered by the v0.44 workflow / gate-on tests instead.
    from cozone.core import bt_policy
    bt_policy.override_bt_enabled(False)

    attempts = []
    def forbidden(*args, **kwargs):
        attempts.append("network/process")
        raise AssertionError("resource UI must not start user programs or network in this test")
    socket.create_connection = forbidden
    socket.socket.connect = forbidden
    original_popen = subprocess.Popen
    subprocess.Popen = forbidden
    app = QApplication.instance() or QApplication(["v026-resource-ui"])
    app.setStyle("Fusion")
    from cozone.gui import theme
    theme.bootstrap(app, appearance)
    _child_checkpoint(home, "qt-ready", appearance, scale)
    warnings = []
    from PySide6.QtCore import qInstallMessageHandler
    previous_handler = qInstallMessageHandler(lambda kind, context, text: warnings.append(text))

    def pump(predicate=lambda: True, timeout=5):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            _process_gui_events(app)
            if predicate():
                return True
            time.sleep(.003)
        return bool(predicate())

    def select(widget, row, clear=True):
        index = widget.model.index(row, 0)
        flags = QItemSelectionModel.Select | QItemSelectionModel.Rows
        if clear:
            flags |= QItemSelectionModel.Clear
        widget.table.selectionModel().select(index, flags)
        widget.table.selectionModel().setCurrentIndex(index, QItemSelectionModel.NoUpdate)

    catalog = load_builtin_catalog()
    legacy_catalog, additional_catalog = load_legacy_builtin_catalog(), load_additional_catalog()
    assert len(catalog.sources) == 35 and len(legacy_catalog.sources) == 28
    assert len(additional_catalog.sources) == 7
    assert catalog.sources[:28] == legacy_catalog.sources
    assert catalog.sources[28:] == additional_catalog.sources
    assert all(catalog.metadata[key] == value for key, value in legacy_catalog.metadata.items())
    class Store:
        def __init__(self):
            self.saved = ()
            self.favs = ()
            self.closed = 0
        def sources(self):
            return self.saved
        def save_sources(self, sources):
            self.saved = tuple(sources)
        def save_favorites(self, hits):
            self.favs = tuple(hits)
            return len(hits)
        def favorites(self, query=""):
            return self.favs
        def remove_favorites(self, keys):
            old = len(self.favs)
            self.favs = tuple(h for h in self.favs if h.key not in keys)
            return old - len(self.favs)
        def close(self):
            self.closed += 1
    class Controller(QObject):
        changed = Signal(object)
        page_ready = Signal(object)
        finished = Signal()
        def __init__(self, sources):
            super().__init__()
            self.sources = tuple(sources)
            self.hits = ()
            self.state = "idle"
            self.generation = 0
            self.keyword = ""
            self.calls = []
            self.closed = 0
        def publish(self, *, generation=None, keyword=None, hits=None, error=""):
            if hits is not None:
                self.hits = tuple(hits)
            self.changed.emit(dict(state=self.state, generation=self.generation if generation is None else generation,
                keyword=self.keyword if keyword is None else keyword, hits=self.hits, total_loaded=len(self.hits),
                truncated=False, sources={self.sources[0].id: dict(state="error" if error else "finished",
                error=error, page=1, count=len(self.hits), has_more=True)}))
        def start(self, keyword, options=None):
            assert isinstance(options, SearchOptions)
            self.generation += 1
            self.keyword, self.state, self.hits = keyword, "searching", ()
            self.calls.append(("start", keyword))
            self.publish()
        def pause(self):
            self.state = "paused"
            self.calls.append(("pause",))
            self.publish()
        def resume(self):
            self.state = "searching"
            self.calls.append(("resume",))
            self.publish()
        def load_more(self):
            self.calls.append(("more",))
        def set_sources(self, sources):
            self.sources = tuple(sources)
        def close(self):
            self.closed += 1
            self.state = "closed"
            self.publish()

    a = ResourceHit("s1", "<b>alpha</b> & literal", magnet="magnet:?xt=urn:btih:" + "a" * 40,
                    size_bytes=1024, source_name="源一", date_text="2026-10-01")
    b = ResourceHit("s2", "Beta resource", magnet="magnet:?xt=urn:btih:" + "b" * 40,
                    size_bytes=4096, source_name="源二", date_text="2026-11-01")
    c = ResourceHit("s3", "Unknown size", source_name="源三")
    store, controller = Store(), Controller(catalog.sources)
    widget = ResourceSearchWidget(store=store, controller=controller)
    widget.resize(720, 480)
    widget.show()
    assert pump(lambda: widget.isVisible())
    assert controller.calls == [] and widget.model.rowCount() == 0
    assert widget.source_model.rowCount() == 35
    statuses = [widget.source_model.data(widget.source_model.index(i, 1)) for i in range(35)]
    assert "source" not in statuses and any(s in ("已启用", "已停用") for s in statuses)
    assert all(s in ("已启用", "已停用", "暂不支持") for s in statuses)
    capability_report = _exercise_capability(home, catalog)
    status_source = ResourceSource("status-check", "Owned status", "https://example.invalid/search?q={keyword}")
    status_model = ResourceSourcesModel((status_source,))
    for internal, chinese in (("enabled", "已启用"), ("disabled", "已停用"), ("idle", "待查询"),
            ("queued", "待查询"), ("searching", "查询中"), ("resolving", "读取磁力中"),
            ("paused", "已暂停"), ("rate_limited", "限流等待"), ("needs_proxy", "需要代理"),
            ("error", "失败"), ("finished", "已完成"), ("cancelled", "已取消"),
            ("closed", "已关闭"), ("unsupported", "暂不支持"), ("new-provider-state", "未知状态（new-provider-state）")):
        state = {status_source.id: dict(state=internal, error="实际原因 <raw>&")}
        status_model.set_states(state)
        index = status_model.index(0, 1)
        assert status_model.data(index, Qt.DisplayRole) == chinese + "：实际原因 <raw>&"
        assert status_model.data(index, Qt.AccessibleTextRole) == status_model.data(index, Qt.DisplayRole)
        tip = status_model.data(index, Qt.ToolTipRole)
        assert internal in tip and "实际原因 &lt;raw&gt;&amp;" in tip
        assert status_model._states[status_source.id]["state"] == internal
        assert state[status_source.id]["state"] == internal
    assert not widget.start_button.hasFocus()  # no default button admission on widget open
    widget.keyword.setText("alpha")
    QTest.keyClick(widget.keyword, Qt.Key_Return)
    assert pump(lambda: controller.calls == [("start", "alpha")])
    widget.pause_button.click()
    assert pump(lambda: widget.pause_button.text().startswith("继续"))
    widget.pause_button.click()
    assert pump(lambda: widget.pause_button.text().startswith("暂停"))
    controller.state = "finished"
    controller.publish(hits=(a, b, c), error="owned source failure <literal>")
    assert pump(lambda: widget.model.rowCount() == 3)
    assert widget.next_button.isEnabled()
    widget.next_button.click()
    assert ("more",) in controller.calls
    assert "owned source failure" in widget.source_model.data(widget.source_model.index(0, 1))
    assert "未知" == widget.model.data(widget.model.index(2, 1))
    assert widget.model.data(widget.model.index(0, 0)) == a.title
    assert widget.model.data(widget.model.index(2, 4)) == "暂无磁链"
    assert widget.model.data(widget.model.index(0, 4)) == "已识别磁链"
    assert widget.model.headerData(4, Qt.Horizontal) == "磁链信息"
    select(widget, 1)
    persistent = QPersistentModelIndex(widget.model.index(1, 0))
    controller.publish(hits=(a, b, c, replace(a, source_id="other", source_name="另一个源")))
    assert pump(lambda: "另一个源" in widget.model.data(widget.model.index(0, 3)))
    assert widget.selected_hits()[0].key == b.key
    widget._set_sort("title", True)
    assert widget.selected_hits()[0].key == b.key
    assert persistent.data(KEY_ROLE) == b.key
    widget.loaded_filter.setText("beta")
    assert pump(lambda: widget.model.rowCount() == 1)
    assert widget.selected_hits()[0].key == b.key
    assert "已加载" in widget.loaded_label.text()
    widget.loaded_filter.clear()
    assert pump(lambda: widget.model.rowCount() == 3)
    widget._set_sort("relevance", False)
    select(widget, 0)
    assert widget.selected_hits()[0].key == a.key
    # v0.44: download_requested is the explicit revival signal (inert while the gate
    # is closed); the retirement-era download APIs below stay removed.
    removed_bt_apis = ("request_download", "choose_slow_download", "download_button",
                       "show_admissions", "cancel_pending_download", "_pending_download", "convert_torrent",
                       "cancel_metadata", "metadata_pending", "_metadata_worker")
    assert all(not hasattr(widget, name) for name in removed_bt_apis)
    assert hasattr(widget, "download_requested")
    assert not hasattr(widget.model, "set_admissions") and not hasattr(widget.model, "mark_requested")
    assert widget.model.columnCount() == 5
    # Right click a different row: menu dispatch must act on that row, not old selection.
    def trigger_copy():
        menu = app.activePopupWidget()
        assert isinstance(menu, QMenu)
        assert not any(any(word in action.text() for word in ("下载", "限速", "种子", "元数据"))
                       for action in menu.actions())
        action = next(action for action in menu.actions() if action.text() == "复制磁链")
        action.trigger()
        menu.close()
    QTimer.singleShot(10, trigger_copy)
    widget._context_menu(widget.table.visualRect(widget.model.index(1, 0)).center())
    assert QApplication.clipboard().text() == b.magnet and widget.selected_hits()[0].key == b.key
    assert widget.keyword.text() == "alpha" and "已复制 1" in widget.status.text()
    select(widget, 2)
    widget.copy_selected()
    assert QApplication.clipboard().text() == b.magnet and "尚无有效磁链" in widget.status.text()
    select(widget, 0)
    select(widget, 2, clear=False)
    widget.copy_selected()
    assert QApplication.clipboard().text() == a.magnet and "已复制 1" in widget.status.text()
    assert widget.keyword.text() == "alpha" and widget.model.rowCount() == 3
    select(widget, 1)
    widget.save_favorites()
    assert store.favs[0].key == b.key
    widget.favorites_only.setChecked(True)
    assert widget.model.rowCount() == 1
    widget.favorites_only.setChecked(False)
    assert widget.model.rowCount() == 3
    select(widget, 1)
    widget.table.setFocus()
    QTest.keyClick(widget.table, Qt.Key_C, Qt.ControlModifier)
    assert QApplication.clipboard().text() == b.magnet
    widget.show_details()
    detail = widget._child_dialogs[-1]
    assert b.title in detail.findChild(QPlainTextEdit).toPlainText()
    detail.close()
    widget.show_qr()
    assert len(widget._child_dialogs) == 1
    widget._child_dialogs[-1].close()
    export_path = home / "resources.json"
    original_save = QFileDialog.getSaveFileName
    QFileDialog.getSaveFileName = lambda *args, **kwargs: (str(export_path), "JSON (*.json)")
    widget.export_selected()
    assert export_path.exists() and "已导出 1" in widget.status.text()
    # Link actions never resurrect native metadata/conversion or queue state.
    exported = json.loads(export_path.read_text("utf8"))
    assert exported and b.title in export_path.read_text("utf8")
    assert all(not hasattr(widget, name) for name in removed_bt_apis)
    assert not native_attempts and not attempts
    assert not list(home.rglob("*.torrent")) and not list(home.rglob("*.fastresume"))
    QFileDialog.getSaveFileName = original_save
    proxy = []
    widget.proxy_requested.connect(lambda: proxy.append(True))
    widget.proxy_button.click()
    assert proxy == [True]
    dialog = ResourceSourcesDialog(catalog.sources, widget, metadata=catalog.metadata)
    assert dialog.model.rowCount() == 35
    for i, source in enumerate(catalog.sources):
        flags = dialog.model.flags(dialog.model.index(i, 0))
        assert bool(flags & Qt.ItemIsUserCheckable) == (not bool(unsupported_reason(source)))
    supported = next(i for i, s in enumerate(catalog.sources) if not unsupported_reason(s))
    dialog.model.setData(dialog.model.index(supported, 0), Qt.Unchecked, Qt.CheckStateRole)
    assert not dialog.sources[supported].enabled
    dialog.close()
    dialog.deleteLater()
    original_exec = ResourceSourcesDialog.exec
    ResourceSourcesDialog.exec = lambda self: QDialog.Accepted
    widget.manage_sources()
    ResourceSourcesDialog.exec = original_exec
    assert len(store.saved) == 35 and controller.sources == store.saved
    # Missing optional QR module is honest, not an empty fake image.
    qr_module = sys.modules.get("cozone.gui.resource_qr_dialog")
    sys.modules["cozone.gui.resource_qr_dialog"] = None
    widget.show_qr()
    assert "二维码模块未就绪" in widget.status.text()
    if qr_module is not None:
        sys.modules["cozone.gui.resource_qr_dialog"] = qr_module
    else:
        sys.modules.pop("cozone.gui.resource_qr_dialog", None)
    # Restart + out-of-order results: older generation and wrong-keyword snapshots are refused.
    widget.keyword.setText("new")
    widget.start_search()
    assert pump(lambda: widget._generation == controller.generation)
    controller.publish(generation=controller.generation - 1, keyword="alpha", hits=(a,))
    controller.publish(keyword="wrong", hits=(a,))
    app.processEvents()
    assert widget.model.rowCount() == 0
    controller.publish(hits=(b,))
    assert pump(lambda: widget.model.rowCount() == 1)
    # Layout uses logical pixels, native palette, actual scaled raster and reachable focus.
    widget.resize(720, 480)
    app.processEvents()
    assert widget.size().width() == 720 and widget.size().height() == 480
    assert abs(widget.devicePixelRatioF() - float(scale)) < .01
    assert widget.table.viewport().width() > 100 and widget.table.viewport().height() > 80
    assert widget.table.palette().color(QPalette.Base) == app.palette().color(QPalette.Base)
    for button in (widget.start_button, widget.pause_button, widget.next_button, widget.proxy_button,
                   widget.copy_button, widget.favorite_button, widget.export_button, widget.enrich_button):
        assert button.width() >= button.fontMetrics().horizontalAdvance(button.text().replace("&", "")) + 6
    widget.activateWindow()
    app.processEvents()
    widget.keyword.setFocus()
    reached = set()
    for _ in range(55):
        focus = app.focusWidget()
        if focus:
            reached.add(focus)
        QTest.keyClick(focus or widget, Qt.Key_Tab)
        app.processEvents()
    assert {widget.keyword, widget.proxy_button, widget.loaded_filter, widget.table, widget.more_button} <= reached, (
        [(w.metaObject().className(), w.objectName(), getattr(w, 'text', lambda: '')()) for w in reached])
    assert widget.grab().save(str(home / "720x480.png"))
    # Model batch insertion is one notification, not per-cell objects or animations.
    model = ResourceSearchModel()
    inserted = []
    model.rowsInserted.connect(lambda parent, first, last: inserted.append((first, last)))
    model.set_hits((a,))
    model.set_hits((a, b, c))
    assert inserted == [(0, 0), (1, 2)]
    model.set_filter("", SearchOptions(sort_by="size", descending=True))
    assert model.hits[-1].size_bytes is None
    # Permit only the exact repository-owned regex and pure parser helpers. No user
    # Programs, arbitrary scripts or network processes are allowed by this seam.
    from cozone.core import resource_regex_worker
    from tests.tools.v026_owned_parse_guard import owned_parse_command, owned_parse_spawn
    regex_processes = []
    regex_threads = []
    parse_processes = []
    parse_threads = []
    def owned_regex_popen(command, *args, **kwargs):
        expected = [sys.executable, "-I", "-B", resource_regex_worker.__file__]
        if owned_parse_command(command, executable=sys.executable, root=ROOT, cwd=kwargs.get("cwd")):
            if args or not owned_parse_spawn(command, executable=sys.executable, root=ROOT,
                                             options=kwargs, owned_temp_root=home):
                return forbidden(command)
            process = original_popen(command, **kwargs)
            parse_processes.append(process)
            parse_threads.append(threading.get_ident())
            return process
        if list(command) != expected:
            return forbidden(command)
        process = original_popen(command, *args, **kwargs)
        regex_processes.append(process)
        regex_threads.append(threading.get_ident())
        return process
    subprocess.Popen = owned_regex_popen
    # Actual controller + fake transport parses API DTOs, then real regex
    # matching/cancellation/timeout runs without ever fetching the source again.
    api_source = ResourceSource("owned-api", "Owned API", "https://example.invalid/search?q={keyword}&page={page}",
                                is_api=True, api=ApiMapping())
    fetched = []
    api_rows = [dict(title="owned alpha 1080p", hash="c"*40, size=123),
                dict(title="owned beta 2160p", hash="d"*40, size=456),
                dict(title="owned " + "a" * 2048 + "!", hash="e"*40, size=789)]
    def fetcher(url, **kwargs):
        fetched.append((url, threading.get_ident()))
        return FetchResponse(url, 200, json.dumps({"data": {"list": api_rows}}).encode())
    actual = ResourceSearchController((api_source,), fetcher=fetcher)
    actual_widget = ResourceSearchWidget(store=Store(), controller=actual)
    actual_widget._advanced = replace(actual_widget._advanced, regex="owned")
    actual_widget.keyword.setText("owned")
    actual_widget.start_search()
    assert pump(lambda: actual_widget.model.rowCount() == 3)
    assert fetched and fetched[0][1] != threading.get_ident()
    select(actual_widget, 1)
    selected_key = actual_widget.selected_hits()[0].key
    ticks = []
    heartbeat = QTimer()
    heartbeat.setInterval(10)
    heartbeat.timeout.connect(lambda: ticks.append(time.monotonic()))
    heartbeat.start()
    def edit_regex(pattern):
        def accept_expression():
            modal = app.activeModalWidget()
            field = modal.findChild(QLineEdit, "resourceRegexFilter")
            assert field is not None and field.isEnabled()
            field.setText(pattern)
            modal.accept()
        QTimer.singleShot(0, accept_expression)
        started = time.monotonic()
        actual_widget.edit_filters()
        assert time.monotonic() - started < .75, "GUI waited for regex helper"
    edit_regex(r"(?:alpha|beta)\s+\d+p$")
    assert pump(lambda: actual_widget.model.rowCount() == 2 and not actual_widget._filtering)
    assert actual_widget.selected_hits()[0].key == selected_key
    last_keys = tuple(h.key for h in actual_widget.model.hits)
    edit_regex("[")
    assert pump(lambda: bool(actual_widget._filter_error))
    assert "正则" in actual_widget.status.text() and "无效" in actual_widget.status.text()
    assert tuple(h.key for h in actual_widget.model.hits) == last_keys
    assert actual_widget.selected_hits()[0].key == selected_key
    before_ticks = len(ticks)
    edit_regex(r"(a+)+$")
    assert pump(lambda: "超时" in actual_widget._filter_error, timeout=5)
    assert len(ticks) - before_ticks >= 20, "Qt heartbeat stopped while regex timed out"
    assert tuple(h.key for h in actual_widget.model.hits) == last_keys
    assert actual_widget.selected_hits()[0].key == selected_key
    assert len(fetched) == 1, "refilter must never restart source/network fetching"
    # Clear restores all loaded raw hits without a new request.
    edit_regex("")
    assert pump(lambda: actual_widget.model.rowCount() == 3 and not actual_widget._filtering)
    assert len(fetched) == 1
    before_close_processes = len(regex_processes)
    edit_regex(r"(a+)+$")
    assert pump(lambda: actual_widget._filtering and len(regex_processes) > before_close_processes)
    stopped_at = time.monotonic()
    actual_widget.shutdown()
    assert time.monotonic() - stopped_at < .25, "window close blocked on regex"
    assert actual.shutdown(3000)
    heartbeat.stop()
    app.processEvents()
    assert all(p.poll() is not None for p in regex_processes)
    assert all(p.stdin.closed and p.stdout.closed and p.stderr.closed for p in regex_processes)
    assert all(t != threading.get_ident() for t in regex_threads)
    assert parse_processes and all(p.returncode == 0 and p._handle.closed for p in parse_processes)
    assert all(p.stdin.closed and p.stdout.closed and p.stderr is None for p in parse_processes)
    assert all(t != threading.get_ident() for t in parse_threads)
    assert len(fetched) == 1 and not attempts
    actual_widget.deleteLater()
    pump()
    _child_checkpoint(home, "regex-finished-before-details", appearance, scale)
    details_report = _exercise_details(app, pump, select)
    _child_checkpoint(home, "details-finished-before-catalog", appearance, scale)
    sync_report = _exercise_catalog_sync(app, pump, select, catalog)
    _child_checkpoint(home, "catalog-finished-before-shutdown", appearance, scale)
    # Default factory loads the production catalog and an independent store,
    # but does not start any source or inspect real subscription state.
    from cozone.core.resource_store import ResourceStore
    default_store = ResourceStore(home / "owned-resource.sqlite3")
    default_widget = ResourceSearchWidget(store=default_store)
    assert default_widget.source_model.rowCount() == 35 and default_widget.controller.state == "idle"
    default_widget.shutdown()
    default_widget.deleteLater()
    default_store.close()
    pump()
    # HTTP detail ownership is exercised below; a closed link-only widget must
    # also reject every late view/action without changing clipboard or files.
    before = widget.model.hits
    before_clipboard = QApplication.clipboard().text()
    before_export = export_path.read_bytes()
    widget.shutdown()
    assert widget.wait_for_shutdown(1)
    widget.shutdown()
    controller.publish(hits=(c,))
    widget._on_changed(dict(generation=999, keyword="new", hits=(c,), state="finished"))
    widget._on_page(SearchPage(c.source_id, (c,)))
    widget.read_source_links()
    widget.copy_selected()
    widget.export_selected()
    widget.cancel_detail_reading()
    _process_gui_events(app)
    assert widget.model.hits == before and controller.closed == 1
    assert QApplication.clipboard().text() == before_clipboard and export_path.read_bytes() == before_export
    assert all(not hasattr(widget, name) for name in removed_bt_apis)
    widget.close()
    widget.deleteLater()
    _child_checkpoint(home, "before-final-deferred-delete", appearance, scale)
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    _child_checkpoint(home, "final-deferred-delete-finished", appearance, scale)
    assert not attempts
    assert not native_attempts and not any(name in sys.modules for name in forbidden_modules)
    assert not any("Could not parse" in w or "still running" in w for w in warnings), warnings
    QTimer.singleShot(0, app.quit)
    exit_code = app.exec()
    qInstallMessageHandler(previous_handler)
    assert all(p.stdin.closed and p.stdout.closed and p.stderr is None for p in parse_processes)
    assert all(t != threading.get_ident() for t in parse_threads)
    _child_checkpoint(home, "child-assertions-finished", appearance, scale)
    report = dict(ok=True, catalog=35, legacy_catalog=28, additional_catalog=7,
        removed_bt_apis_absent=True, theme=appearance, dpr=float(scale), event_loop_exit=exit_code,
        forbidden_attempts=attempts, shutdown_once=controller.closed == 1, selection_stable=True,
        right_click_target=True, qt_warnings=warnings, regex_heartbeat_ticks=len(ticks),
        regex_processes=[dict(pid=p.pid, exit_code=p.returncode) for p in regex_processes],
        parse_processes=[dict(pid=p.pid, exit_code=p.returncode, handle_closed=p._handle.closed)
                         for p in parse_processes],
        regex_refilter_network_requests=len(fetched), detail_resolution=details_report,
        browser_capability=capability_report, catalog_sync=sync_report,
        six_env={key: os.environ[key] for key in ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP")})
    (home / "ui-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), "utf8")
    print("V026 RESOURCE UI REAL QT NORMAL EXIT", json.dumps(report, ensure_ascii=False))


def _exercise_catalog_sync(app, pump, select, catalog):
    import threading
    import time
    from dataclasses import replace
    from PySide6.QtCore import QCoreApplication, QEvent, QObject, Qt, Signal
    from cozone.core import resource_catalog_update as updates
    from cozone.core.resource_models import FetchResponse, ResourceHit
    from cozone.core.resource_transport import ResourceFetchError
    from cozone.gui.resource_search_dialog import ResourceSearchWidget
    from cozone.gui.resource_sources_dialog import ResourceSourcesDialog

    initial = (replace(catalog.sources[0], enabled=False), *catalog.sources[1:])
    class Store:
        def __init__(self):
            self.current = tuple(initial)
            self.saved = []
            self.fail = False
        def sources(self):
            return self.current
        def save_sources(self, sources):
            if self.fail:
                raise OSError("owned storage denied")
            self.current = tuple(sources)
            self.saved.append(self.current)
    class Controller(QObject):
        changed = Signal(object)
        page_ready = Signal(object)
        finished = Signal()
        def __init__(self):
            super().__init__()
            self.sources = tuple(initial)
            self.hits = (ResourceHit("existing", "owned retained row", magnet="magnet:?xt=urn:btih:" + "a"*40),)
            self.generation = 0
            self.state = "idle"
            self.calls = []
        def set_sources(self, sources):
            self.sources = tuple(sources)
            self.generation += 1
            self.calls.append("set_sources")
        def start(self, keyword, options=None):
            self.generation += 1
            self.calls.append("start")
        def close(self):
            self.state = "closed"
            self.generation += 1
    store, controller = Store(), Controller()
    raw = json.loads((ROOT / "cozone" / "resources" / "resource-catalog.json").read_text("utf8"))
    changed_url = catalog.sources[0].search_url + "&owned-sync=1"
    pool = raw["respool"].replace(catalog.sources[0].search_url, changed_url, 1)
    pool += ("\nOwned sync extra\tTrue\tFalse\thttps://sync.example.invalid/?q={keyword}&p={page}"
             "\t<article\t只有一页\tFALSE\tUrlEncode\tFalse\t\tFalse\n"
             "私人代理服务=\tDO-NOT-IMPORT-SUBSCRIPTION\n")
    payloads = {updates.RESPOOL_URL: pool.encode("utf8"), updates.API_MAPPING_URL: raw["api_mapping"].encode("utf8")}
    calls = []
    def fixture_fetch(url, **kwargs):
        assert threading.current_thread() is not threading.main_thread()
        assert url in payloads and url.startswith("https://")
        assert kwargs["allow_loopback"] is False and kwargs["proxy_url"] is None
        assert 0 < kwargs["deadline"] - time.monotonic() <= 15
        calls.append(url)
        return FetchResponse(url, 200, payloads[url])
    widget = ResourceSearchWidget(store=store, controller=controller)
    widget.keyword.setText("draft input must survive")
    retained_hits = widget.model.hits
    select(widget, 0)
    widget.copy_selected()
    copied = app.clipboard().text()
    assert copied == controller.hits[0].magnet
    # v0.44: download_requested is the revival signal (inert with the gate closed)
    assert hasattr(widget, "download_requested") and not hasattr(widget, "request_download")
    app.processEvents()
    assert calls == [] and store.saved == [] and controller.calls == []
    old_fetch = updates.fetch
    updates.fetch = fixture_fetch
    try:
        action = next(a for a in widget.more_menu.actions() if "同步 BTSOU 公开规则" in a.text())
        action.trigger()
        assert pump(lambda: widget._catalog_preview is not None and widget._catalog_worker is None)
        preview = widget._catalog_preview
        assert isinstance(preview, ResourceSourcesDialog)
        assert preview.windowModality() == Qt.NonModal
        assert len(calls) == 2 and not store.saved and not controller.calls
        assert widget.model.hits == retained_hits and widget.keyword.text() == "draft input must survive"
        assert "新增 1" in preview.diff_summary.text() and "规则变化 1" in preview.diff_summary.text()
        assert preview.model.rowCount() == 36 and not preview.sources[0].enabled
        assert "SHA-256" in preview.details.toPlainText() and updates.RESPOOL_URL in preview.details.toPlainText()
        preview.reject()
        pump()  # Return to the GUI loop before starting the next worker/action.
        assert not store.saved and not controller.calls and widget.source_model.sources == tuple(initial)
        assert app.clipboard().text() == copied
        # An explicit second action stages and then applies only on Save/Accepted.
        widget.sync_public_catalog(fetcher=fixture_fetch)
        assert pump(lambda: widget._catalog_preview is not None and widget._catalog_worker is None)
        assert not store.saved
        widget._catalog_preview.accept()
        pump()
        assert len(store.saved) == 1 and controller.calls == ["set_sources"]
        installed = store.current
        assert len(installed) == 36 and not installed[0].enabled
        assert {source.id for source in catalog.sources[28:]} <= {source.id for source in installed}
        assert not any(s.enabled for s in installed if s.browser_required)
        assert "DO-NOT-IMPORT-SUBSCRIPTION" not in str([s.to_dict() for s in installed])
        assert widget.keyword.text() == "draft input must survive" and app.clipboard().text() == copied
        # Source failure and storage failure preserve the old installed rules.
        def bad_fetch(url, **kwargs):
            raise ResourceFetchError("owned public table failure")
        widget.sync_public_catalog(fetcher=bad_fetch)
        assert pump(lambda: widget._catalog_worker is None and "同步失败" in widget.status.text())
        assert store.current == installed and widget.source_model.sources == installed
        assert controller.calls == ["set_sources"]
        store.fail = True
        widget.sync_public_catalog(fetcher=fixture_fetch)
        assert pump(lambda: widget._catalog_preview is not None and widget._catalog_worker is None)
        widget._catalog_preview.accept()
        pump()
        assert "应用失败" in widget.status.text() and "保留原有源" in widget.status.text()
        assert store.current == installed and controller.calls == ["set_sources"]
        store.fail = False
        # Cancellation cannot report physical completion while a fetch is still
        # running, even after its stop signal has been received.
        entered, gate = threading.Event(), threading.Event()
        stopped_seen = []
        def blocking_fetch(url, **kwargs):
            entered.set()
            assert gate.wait(4)
            stopped_seen.append(kwargs["stop"]())
            return fixture_fetch(url, **kwargs)
        widget.sync_public_catalog(fetcher=blocking_fetch)
        assert pump(entered.is_set)
        widget.cancel_catalog_sync()
        assert widget.catalog_pending and not widget.wait_for_shutdown(1)
        assert controller.calls == ["set_sources"] and widget.model.hits == retained_hits
        gate.set()
        assert widget.wait_for_shutdown(1500)
        assert pump(lambda: widget._catalog_worker is None)
        assert stopped_seen == [True] and widget._catalog_preview is None and len(store.saved) == 1
        # A new query invalidates a pending response AND an already shown preview.
        entered.clear()
        gate.clear()
        widget.sync_public_catalog(fetcher=blocking_fetch)
        assert pump(entered.is_set)
        widget.start_search()
        gate.set()
        assert widget.wait_for_shutdown(1500)
        assert pump(lambda: widget._catalog_worker is None)
        assert widget._catalog_preview is None and store.current == installed
        widget.sync_public_catalog(fetcher=fixture_fetch)
        assert pump(lambda: widget._catalog_preview is not None and widget._catalog_worker is None)
        obsolete = widget._catalog_preview
        widget.start_search()
        assert widget._catalog_preview is None
        try:
            obsolete.accept()
        except RuntimeError:
            pass
        assert len(store.saved) == 1 and controller.calls.count("set_sources") == 1
        entered.clear()
        gate.clear()
        widget.sync_public_catalog(fetcher=blocking_fetch)
        assert pump(entered.is_set)
        closed_at = time.monotonic()
        widget.shutdown()
        assert time.monotonic() - closed_at < .25
        assert widget.catalog_pending and not widget.wait_for_shutdown(1)
        gate.set()
        assert widget.wait_for_shutdown(1500) and not widget.catalog_pending
        app.processEvents()
        assert len(store.saved) == 1 and app.clipboard().text() == copied
        assert widget.keyword.text() == "draft input must survive"
    finally:
        updates.fetch = old_fetch
        widget.shutdown()
        widget.close()
        widget.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    return dict(explicit_only=True, preview_confirmed=True, post_confirmation_saves=len(store.saved),
                late_rejected=True, actual_completion=True, private_fields_ignored=True, fixed_https_calls=len(calls))


def _exercise_capability(home, catalog):
    import importlib.util
    from PySide6.QtCore import QCoreApplication, QEvent, Qt
    from cozone.gui.resource_sources_dialog import (
        ResourceSourcesDialog, ResourceSourcesModel, dynamic_source_capability, unsupported_reason,
    )
    dynamic = tuple(source for source in catalog.sources if source.browser_required)
    assert len(dynamic) == 4 and not any(s.enabled for s in dynamic)
    sentinel = object()
    old_frozen = getattr(sys, "frozen", sentinel)
    old_bundle = getattr(sys, "_MEIPASS", sentinel)
    old_find = importlib.util.find_spec
    before_modules = {name for name in sys.modules if name.startswith("PySide6.QtWebEngine")}
    bundle = home / "fake-capability-bundle"
    bundle.mkdir()
    marker = bundle / "cozone_variant.txt"
    calls = []
    specs_present = [True]
    def module_spec_only(name):
        assert name in ("PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets")
        calls.append(name)
        return object() if specs_present[0] else None
    importlib.util.find_spec = module_spec_only
    try:
        sys.frozen = True
        sys._MEIPASS = str(bundle)
        marker.write_text("full\n", "utf8")
        assert dynamic_source_capability()[0]
        full = ResourceSourcesDialog(catalog.sources)
        assert full.model.capability[0]
        for source in dynamic:
            row = next(i for i, s in enumerate(full.sources) if s.id == source.id)
            index = full.model.index(row, 0)
            assert not full.sources[row].enabled
            assert full.model.data(index, Qt.CheckStateRole) == Qt.Unchecked
            assert full.model.flags(index) & Qt.ItemIsUserCheckable
            assert full.model.data(full.model.index(row, 1)) == "已停用"
            full._details(index, full.model.index(-1, -1))
            assert "动态浏览器解析" in full.details.toPlainText()
            assert "当前只提供 HTTP" not in full.details.toPlainText()
            assert full.model.setData(index, Qt.Checked, Qt.CheckStateRole)
            assert full.sources[row].enabled
        assert not any(s.enabled for s in dynamic), "catalog defaults must stay immutable/disabled"
        full.close()
        full.deleteLater()
        calls.clear()
        marker.write_text("lite", "utf8")
        assert not dynamic_source_capability()[0] and "lite" in dynamic_source_capability()[1]
        assert calls == [], "lite marker must fail closed even if specs are installed"
        lite = ResourceSourcesModel(dynamic, editable=True)
        for row in range(4):
            index = lite.index(row, 0)
            assert not lite.flags(index) & Qt.ItemIsUserCheckable
            assert not lite.setData(index, Qt.Checked, Qt.CheckStateRole)
            assert lite.data(lite.index(row, 1), Qt.DisplayRole) == "暂不支持"
            assert "lite" in lite.data(lite.index(row, 1), Qt.ToolTipRole)
        assert not any(s.enabled for s in lite.sources)
        for value in ("", "unknown", "full-custom", "full" + " " * 40 + "bad"):
            marker.write_text(value, "utf8")
            assert not dynamic_source_capability()[0]
        marker.unlink()
        assert not dynamic_source_capability()[0]
        assert calls == []
        marker.write_text("full", "utf8")
        specs_present[0] = False
        assert not dynamic_source_capability()[0] and "组件" in dynamic_source_capability()[1]
        sys.frozen = False
        specs_present[0] = True
        calls.clear()
        assert dynamic_source_capability()[0]
        assert calls == ["PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets"]
        specs_present[0] = False
        assert not dynamic_source_capability()[0]
        assert unsupported_reason(dynamic[0])
        static = next(s for s in catalog.sources if not s.browser_required)
        assert not unsupported_reason(static), "HTTP sources must not require WebEngine"
    finally:
        importlib.util.find_spec = old_find
        for name, value in (("frozen", old_frozen), ("_MEIPASS", old_bundle)):
            if value is sentinel:
                delattr(sys, name)
            else:
                setattr(sys, name, value)
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    assert before_modules == {name for name in sys.modules if name.startswith("PySide6.QtWebEngine")}
    return dict(dynamic_sources=4, full_checkable=True, lite_blocked=True,
                unknown_blocked=True, source_spec_only=True)


def _exercise_details(app, pump, select):
    import threading
    import time
    from PySide6.QtCore import QPersistentModelIndex
    from PySide6.QtWidgets import QApplication
    from cozone.core.resource_models import FetchResponse, ResourceHit, ResourceSource
    from cozone.gui.resource_search_controller import ResourceSearchController
    from cozone.gui.resource_search_dialog import ResourceSearchWidget

    class EmptyStore:
        def sources(self):
            return ()
    source = ResourceSource("details", "Owned details", "https://detail.example.invalid/search?q={keyword}&page={page}",
                            division="<article")
    foreign = ResourceSource("foreign", "Owned bad link", "https://detail.example.invalid/foreign?q={keyword}&page={page}",
                             division="<article")
    ids = ("one", "many", "samea", "sameb", "late", "empty")
    calls, late_stops = [], []
    entered, gate = threading.Event(), threading.Event()
    def page(title, hashes):
        anchors = "".join(f'<a href="magnet:?xt=urn:btih:{value}">{title} {i}</a>' for i, value in enumerate(hashes))
        return f"<main><h1>{title}</h1>{anchors}</main>".encode()
    def fetcher(url, **kwargs):
        calls.append(url)
        assert threading.current_thread() is not threading.main_thread()
        assert kwargs["allowed_origins"] == ("https://detail.example.invalid",)
        if "/search?" in url:
            body = ("<main>" + "".join(f'<article><a href="https://detail.example.invalid/detail/{ident}">owned detail {ident}</a></article>'
                                      for ident in ids) + "</main>").encode()
        elif "/foreign?" in url:
            body = b'<article><a href="https://evil.example.invalid/detail/external">owned foreign</a></article>'
        elif url.endswith("/one"):
            body = page("owned unique detail", ("1" * 40,))
        elif url.endswith("/many"):
            body = page("owned multiple detail", ("2" * 40, "3" * 40))
        elif url.endswith("/samea") or url.endswith("/sameb"):
            body = page("owned same identity", ("4" * 40,))
        elif url.endswith("/late"):
            entered.set()
            assert gate.wait(5)
            late_stops.append(kwargs["stop"]())
            body = page("owned late detail", ("5" * 40,))
        elif url.endswith("/empty"):
            body = b"<main><h1>owned empty detail</h1><p>No magnet published</p></main>"
        else:
            raise AssertionError("Unexpected detail request: " + url)
        return FetchResponse(url, 200, body)
    controller = ResourceSearchController((source, foreign), fetcher=fetcher)
    widget = ResourceSearchWidget(store=EmptyStore(), controller=controller)
    widget.resize(720, 480)
    widget.show()
    completed = 0
    try:
        # v0.44: download_requested is the revival signal (inert with the gate closed)
        assert hasattr(widget, "download_requested") and not hasattr(widget, "request_download")
        assert not hasattr(widget, "_detail_chooser") and not hasattr(widget, "_pending_download")
        QApplication.clipboard().setText("owned clipboard must wait for explicit copy")
        clipboard_before = QApplication.clipboard().text()
        widget.keyword.setText("owned")
        widget.start_search()
        assert pump(lambda: widget.model.rowCount() == 7 and controller.state == "finished")
        def row_named(name):
            return next(i for i, hit in enumerate(widget.model.hits) if hit.title == name)
        # Explicit HTTP-source reading replaces a detail row, without creating
        # a queue intent, chooser, clipboard mutation or native metadata request.
        select(widget, row_named("owned detail one"))
        old_one = widget.selected_hits()[0].key
        assert widget.enrich_button.isEnabled() and "来源磁链" in widget.enrich_button.text()
        menu = widget.build_context_menu()
        action = next(a for a in menu.actions() if a.text() == "补全来源磁链")
        assert action.isEnabled()
        assert not any("下载" in a.text() or "种子" in a.text() for a in menu.actions())
        action.trigger()
        menu.deleteLater()
        assert pump(lambda: widget._pending_details is None and controller.state == "finished"
                    and any(hit.info_hash == "1" * 40 for hit in widget.model.hits))
        one = next(hit for hit in widget.model.hits if hit.info_hash == "1" * 40)
        assert old_one in one.origin_keys and widget.keyword.text() == "owned"
        assert widget.selected_keys() == (old_one,)
        assert QApplication.clipboard().text() == clipboard_before
        widget.copy_selected()
        assert QApplication.clipboard().text() == one.magnet
        assert "已复制 1" in widget.status.text()
        completed += 1
        # Several source links remain unselected; only a user's later explicit
        # row selection determines which magnet copy/export/favorites may use.
        select(widget, row_named("owned detail many"))
        old_many = widget.selected_hits()[0].key
        widget.read_source_links()
        assert pump(lambda: widget._pending_details is None and controller.state == "finished"
                    and sum(hit.info_hash in ("2" * 40, "3" * 40) for hit in widget.model.hits) == 2)
        assert not hasattr(widget, "_detail_chooser") and widget.selected_hits() == ()
        assert widget.table.selectionModel().selectedRows() == []
        assert widget.model.row_for_key(old_many) == -1
        assert QApplication.clipboard().text() == one.magnet
        chosen_row = next(i for i, hit in enumerate(widget.model.hits) if hit.info_hash == "3" * 40)
        select(widget, chosen_row)
        explicitly_chosen = widget.selected_hits()[0]
        widget.copy_selected()
        assert QApplication.clipboard().text() == explicitly_chosen.magnet
        assert len(QApplication.clipboard().text().splitlines()) == 1
        completed += 1
        # Two explicitly selected logical rows collapse to one canonical link;
        # both aliases survive, and an old persistent index becomes invalid.
        select(widget, row_named("owned detail samea"))
        first_key = widget.selected_hits()[0].key
        old_index = QPersistentModelIndex(widget.model.index(row_named("owned detail samea"), 0))
        select(widget, row_named("owned detail sameb"), clear=False)
        second_key = next(h.key for h in widget.selected_hits() if h.key != first_key)
        widget.read_source_links()
        assert pump(lambda: widget._pending_details is None and controller.state == "finished"
                    and any(hit.info_hash == "4" * 40 for hit in widget.model.hits))
        assert set(widget.selected_keys()) == {first_key, second_key}
        assert len(widget.selected_hits()) == 1 and not old_index.isValid()
        assert widget.selected_hits()[0].info_hash == "4" * 40
        assert QApplication.clipboard().text() == explicitly_chosen.magnet
        widget.copy_selected()
        copied_same = QApplication.clipboard().text()
        assert copied_same == widget.selected_hits()[0].magnet
        completed += 1
        # Cross-origin details never reach even the owned fake HTTP transport.
        select(widget, row_named("owned foreign"))
        foreign_key = widget.selected_hits()[0].key
        before_calls = len(calls)
        widget.read_source_links()
        assert pump(lambda: widget._pending_details is None and foreign_key in controller.detail_errors)
        assert completed == 3 and len(calls) == before_calls
        assert "origin" in widget.status.text() and "失败" in widget.status.text()
        assert QApplication.clipboard().text() == copied_same
        select(widget, row_named("owned detail empty"))
        empty_key = widget.selected_hits()[0].key
        widget.read_source_links()
        assert pump(lambda: widget._pending_details is None and empty_key in controller.detail_errors)
        assert completed == 3 and "失败" in widget.status.text()
        assert widget.model.row_for_key(empty_key) >= 0 and QApplication.clipboard().text() == copied_same
        # Explicit cancellation rejects a late detail response without copying
        # its result or adding a new selected link to the current search.
        select(widget, row_named("owned detail late"))
        widget.read_source_links()
        assert pump(entered.is_set)
        widget.cancel_detail_reading()
        gate.set()
        assert pump(lambda: late_stops == [True] and controller.state == "cancelled" and not controller.details_pending)
        assert late_stops == [True] and widget._pending_details is None
        assert completed == 3 and QApplication.clipboard().text() == copied_same
        assert not any(hit.info_hash == "5" * 40 for hit in widget.model.hits)
        # Even the same keyword starts a new generation and refuses old work.
        gate.clear()
        entered.clear()
        widget.start_search()
        assert pump(lambda: widget.model.rowCount() == 7 and controller.state == "finished")
        select(widget, row_named("owned detail late"))
        widget.read_source_links()
        assert pump(entered.is_set)
        stale_token = widget._pending_details["generation"]
        widget.start_search()
        gate.set()
        assert pump(lambda: widget.model.rowCount() == 7 and controller.state == "finished")
        assert controller.generation > stale_token and completed == 3
        assert QApplication.clipboard().text() == copied_same
        assert not any(hit.info_hash == "5" * 40 for hit in widget.model.hits)
        # A queued completion from an obsolete multi-link intent is ignored;
        # the retired downloader's chooser has no counterpart in this UI.
        select(widget, row_named("owned detail many"))
        widget.read_source_links()
        stale_intent = widget._pending_details
        assert stale_intent is not None
        widget.start_search()
        assert widget._pending_details is None
        stale_hit = ResourceHit(source.id, "owned obsolete result", magnet="magnet:?xt=urn:btih:" + "2" * 40)
        widget._consume_details(stale_intent, {stale_intent["keys"][0]: (stale_hit,)}, {})
        assert QApplication.clipboard().text() == copied_same
        assert pump(lambda: widget.model.rowCount() == 7 and controller.state == "finished")
        assert completed == 3 and widget.selected_hits() == ()
        # Close remains nonblocking, while controller shutdown cannot falsely
        # claim an owned HTTP call reaped before the blocking transport returns.
        gate.clear()
        entered.clear()
        select(widget, row_named("owned detail late"))
        widget.read_source_links()
        assert pump(entered.is_set)
        closed_at = time.monotonic()
        widget.shutdown()
        assert time.monotonic() - closed_at < .25
        assert not controller.shutdown(1)
        gate.set()
        assert controller.shutdown(2000)
        _process_gui_events(app)
        assert completed == 3 and widget._pending_details is None
        assert late_stops[-1] and QApplication.clipboard().text() == copied_same
        assert not any("evil.example.invalid" in call for call in calls)
        return dict(source_links_only=True, explicit_multi_only=True, merged_logical_keys=2,
                    foreign_blocked=True, late_cancelled=True, completed_readings=completed,
                    close_waited_for_owned_call=True, detail_fetches=len(calls))
    finally:
        gate.set()
        widget.shutdown()
        assert controller.shutdown(2000)
        widget.close()
        widget.deleteLater()
        _process_gui_events(app)


if __name__ == "__main__":
    # argv = -c ROOT TESTFILE HOME APPEARANCE SCALE
    import atexit

    child_home, child_appearance, child_scale = Path(sys.argv[3]), sys.argv[4], sys.argv[5]
    _child_checkpoint(child_home, "before-qt-imports", child_appearance, child_scale)
    atexit.register(_child_checkpoint, child_home, "python-atexit", child_appearance, child_scale)
    _exercise(child_home, child_appearance, child_scale)
    _child_checkpoint(child_home, "exercise-returned-before-teardown", child_appearance, child_scale)
