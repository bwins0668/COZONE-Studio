"""Offscreen native dialog workflow, synthetic store/core and blocked fake fetch only."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from PySide6.QtCore import QEvent, QThread
from PySide6.QtWidgets import QApplication, QLineEdit
from cozone.core import proxy_core as core
from cozone.core.proxy_core import ProxyManager, _Epoch
from cozone.core.proxy_store import ProxyStore
from cozone.gui import proxy_manager_dialog as gui
from cozone.gui.proxy_manager_dialog import ProxyManagerDialog
from test_v026_proxy_core import FakeOwner, node
from test_v026_proxy_secrets import MemorySecrets
from test_v026_proxy_subscriptions import sample

OWNED_PROCESS_RECEIPTS = []


class DialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="og-proxy-dialog-")
        self.manager = ProxyManager(work_dir=self.temp.name)
        self.manager.store = ProxyStore(Path(self.temp.name) / "store.dpapi", secrets_backend=MemorySecrets())
        def spawn(selected):
            return _Epoch(self.manager._counter + 1, selected, "http://synthetic:secret@127.0.0.1:12345",
                          FakeOwner(), Path(tempfile.mkdtemp(dir=self.temp.name)))
        self.manager._spawn_epoch = spawn
        self.dialog = ProxyManagerDialog(manager=self.manager)
        self.dialog.show()
        self.app.processEvents()
    def tearDown(self):
        self.dialog.shutdown()
        self.dialog.close()
        self.wait(lambda: self.dialog._worker is None)
        self.manager.shutdown()
        self.dialog.deleteLater()
        self.app.processEvents()
        self.temp.cleanup()
    def wait(self, predicate, seconds=3):
        deadline = time.monotonic() + seconds
        while not predicate() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.005)
        self.app.processEvents()
        self.assertTrue(predicate())

    def test_preview_confirm_select_stop_native_workflow(self):
        self.assertEqual(self.dialog.url_edit.echoMode(), QLineEdit.Password)
        self.assertEqual(self.manager.state, "stopped")
        self.dialog.yaml_edit.setPlainText(json.dumps(sample()))
        self.dialog.preview_button.click()
        self.wait(lambda: self.dialog._worker is None)
        self.assertIsNotNone(self.dialog._preview)
        self.assertFalse(self.manager.store.path.exists())
        self.assertEqual(self.dialog.table.rowCount(), 1)
        self.dialog.start_button.click()
        self.assertEqual(self.manager.state, "stopped")
        self.dialog.confirm_button.click()
        self.wait(lambda: self.dialog._worker is None)
        self.assertTrue(self.manager.store.path.exists())
        self.assertEqual(self.dialog.yaml_edit.toPlainText(), "")
        self.assertIsNone(self.dialog._preview)
        self.dialog.table.selectRow(0)
        self.dialog.start_button.click()
        self.wait(lambda: self.dialog._worker is None)
        self.assertEqual(self.manager.state, "running")
        self.assertIn("运行中", self.dialog.status_label.text())
        self.assertNotIn("secret", self.dialog.status_label.text())
        self.dialog.stop_button.click()
        self.wait(lambda: self.dialog._worker is None)
        self.assertEqual(self.manager.state, "stopped")

    def test_close_cancel_does_not_release_physical_refresh_lease(self):
        self.manager.store.confirm(self.manager.store.preview(json.dumps(sample()), url="https://example.invalid/"))
        self.manager.start(node())
        entered, release = threading.Event(), threading.Event()
        def fetch(url, **kwargs):
            entered.set()
            release.wait(3)
            return type("Response", (), {"body": json.dumps(sample("new")).encode()})()
        self.manager.preview_refresh = lambda ident, stop=None, route="proxy": self.manager._fetch_preview("https://example.invalid/", "synthetic", ident, fetch, stop, route=route)
        self.dialog._reload()
        self.dialog.refresh_button.click()
        self.wait(entered.is_set)
        self.assertEqual(self.manager.status["active_leases"], 1)
        self.dialog.close()
        self.assertEqual(self.manager.status["active_leases"], 1)
        self.assertEqual(self.manager.state, "running")
        release.set()
        self.wait(lambda: self.dialog._worker is None)
        self.assertEqual(self.manager.status["active_leases"], 0)
        self.assertEqual(self.manager.store.nodes()[0].name, "合成节点")

    def test_complete_yaml_and_partial_nodes_require_visible_confirmation(self):
        value = sample()
        value["proxies"].append(dict(value["proxies"][0], type="unknown", password="PRIVATE-REJECTED-SENTINEL"))
        value["tun"] = {"enable": True}
        value["rules"] = ["MATCH,DIRECT"]
        self.dialog.yaml_edit.setPlainText(json.dumps(value))
        self.dialog.preview_button.click()
        self.wait(lambda: self.dialog._worker is None)
        self.assertFalse(self.manager.store.path.exists())
        self.assertEqual(self.dialog.table.rowCount(), 1)
        diagnostics = self.dialog.diagnostics_view.toPlainText()
        self.assertIn("忽略", diagnostics)
        self.assertIn("节点 2", diagnostics)
        self.assertNotIn("PRIVATE-REJECTED", diagnostics)
        self.assertTrue(self.dialog.diagnostics_view.isVisible())
        self.dialog.confirm_button.click()
        self.wait(lambda: self.dialog._worker is None)
        self.assertEqual(len(self.manager.store.nodes()), 1)
        self.assertEqual(self.manager.state, "stopped")

    def test_all_rejected_nodes_show_diagnostics_without_confirm(self):
        value = {"proxies": [dict(sample()["proxies"][0], type="unknown") for _ in range(12)]}
        self.dialog.yaml_edit.setPlainText(json.dumps(value))
        self.dialog.preview_button.click()
        self.wait(lambda: self.dialog._worker is None)
        self.assertEqual(len(self.dialog._preview.diagnostics), 12)
        self.assertIn("节点 12", self.dialog.diagnostics_view.toPlainText())
        self.assertFalse(self.dialog.confirm_button.isEnabled())
        self.dialog._confirm()
        self.assertFalse(self.manager.store.path.exists())
        self.assertEqual(self.dialog.table.rowCount(), 0)

    def test_close_reopen_cannot_start_unconfirmed_preview(self):
        self.dialog.yaml_edit.setPlainText(json.dumps(sample()))
        self.dialog.preview_button.click()
        self.wait(lambda: self.dialog._worker is None)
        self.assertEqual(self.dialog.table.rowCount(), 1)
        self.dialog.close()
        self.dialog.show()
        self.app.processEvents()
        self.assertEqual(self.dialog.table.rowCount(), 0)
        self.assertIsNone(self.dialog._preview)
        self.dialog.start_button.click()
        self.assertEqual(self.manager.state, "stopped")

    def test_invalid_input_preserves_store_and_shows_safe_failure(self):
        self.dialog.yaml_edit.setPlainText('proxies: [{password: "LEAK-SENTINEL-901')
        self.dialog.preview_button.click()
        self.wait(lambda: self.dialog._worker is None)
        self.assertIn("YAML", self.dialog.preview_label.text())
        self.assertNotIn("LEAK-SENTINEL", self.dialog.preview_label.text())
        self.assertFalse(self.manager.store.path.exists())

    def test_bootstrap_route_is_visible_and_direct_fetch_requires_its_selection(self):
        calls = []
        def fetch(url, **kwargs):
            calls.append(kwargs)
            return type("Response", (), {"body": json.dumps(sample()).encode()})()
        self.manager.preview_url = lambda url, name="synthetic", stop=None, route="proxy": ProxyManager.preview_url(
            self.manager, url, name=name, fetcher=fetch, stop=stop, route=route)
        self.dialog.source_mode.setCurrentIndex(1)
        self.dialog.url_edit.setText("https://example.invalid/sub")
        self.assertEqual(self.dialog.route_combo.currentData(), "proxy")
        self.assertTrue(self.dialog.route_combo.isEnabled())
        self.dialog.preview_button.click()
        self.wait(lambda: self.dialog._worker is None)
        self.assertEqual(calls, [])
        self.assertIsNone(self.dialog._preview)
        self.assertIn("搜索代理未运行", self.dialog.preview_label.text())
        self.dialog.route_combo.setCurrentIndex(1)
        self.assertEqual(self.dialog.route_combo.currentData(), "direct")
        self.dialog.preview_button.click()
        self.wait(lambda: self.dialog._worker is None)
        self.assertEqual(len(calls), 1)
        self.assertIsNone(calls[0]["proxy_url"])
        self.assertIsNotNone(self.dialog._preview)
        self.assertFalse(self.manager.store.path.exists())
        self.dialog.close()
        self.dialog.show()
        self.app.processEvents()
        self.assertEqual(self.dialog.route_combo.currentData(), "proxy")

    def test_success_failure_and_completion_callbacks_are_queued_on_gui_thread(self):
        main_ident = threading.get_ident()
        for fail in (False, True):
            with self.subTest(fail=fail):
                callbacks, running = [], []
                def operation():
                    running.append(threading.get_ident())
                    if fail:
                        raise core.ProxyCoreError("合成错误")
                    return "synthetic-result"
                def success(value):
                    callbacks.append(("success", threading.get_ident(), QThread.currentThread() == self.app.thread()))
                    self.dialog.preview_label.setText(value)
                def failure(value):
                    callbacks.append(("failure", threading.get_ident(), QThread.currentThread() == self.app.thread()))
                    self.dialog.preview_label.setText(value)
                def finished():
                    callbacks.append(("done", threading.get_ident(), QThread.currentThread() == self.app.thread()))
                worker = gui._run_owned(operation, success, failure, finished)
                self.assertTrue(worker.wait(2000))
                self.assertEqual(callbacks, [])  # even an instant job cannot finish before GUI dispatch
                self.assertIn(worker, gui._LIVE_WORKERS)
                self.wait(lambda: len(callbacks) == 2)
                self.assertEqual([x[0] for x in callbacks], ["failure" if fail else "success", "done"])
                self.assertTrue(all(ident == main_ident and same for _, ident, same in callbacks))
                self.assertNotEqual(running, [main_ident])
                self.assertNotIn(worker, gui._LIVE_WORKERS)

    def test_saved_refresh_route_can_be_explicitly_selected_in_paste_mode(self):
        self.manager.store.confirm(self.manager.store.preview(json.dumps(sample()), url="https://example.invalid/"))
        calls = []
        def fetch(url, **kwargs):
            calls.append(kwargs)
            return type("Response", (), {"body": json.dumps(sample()).encode()})()
        self.manager.preview_refresh = lambda ident, stop=None, route="proxy": ProxyManager.preview_refresh(
            self.manager, ident, fetcher=fetch, stop=stop, route=route)
        self.dialog._reload()
        self.assertEqual(self.dialog.source_mode.currentIndex(), 0)
        self.assertTrue(self.dialog.route_combo.isEnabled())
        self.dialog.refresh_button.click()
        self.wait(lambda: self.dialog._worker is None)
        self.assertEqual(calls, [])
        self.dialog.route_combo.setCurrentIndex(1)
        self.dialog.refresh_button.click()
        self.wait(lambda: self.dialog._worker is None)
        self.assertEqual(len(calls), 1)
        self.assertIsNone(calls[0]["proxy_url"])
        self.assertIsNotNone(self.dialog._preview)

    def test_destroyed_dialog_drops_late_result_and_keeps_worker_until_real_finish(self):
        entered, release = threading.Event(), threading.Event()
        def operation():
            entered.set()
            self.assertTrue(release.wait(2))
            return "must-not-touch-a-deleted-widget"
        accepted = []
        self.dialog._operate(operation, accepted.append)
        self.assertTrue(entered.wait(2))
        worker = self.dialog._worker
        self.dialog.shutdown()
        self.dialog.deleteLater()
        self.app.sendPostedEvents(None, QEvent.DeferredDelete)
        self.assertIn(worker, gui._LIVE_WORKERS)
        release.set()
        self.wait(lambda: worker not in gui._LIVE_WORKERS)
        self.assertEqual(accepted, [])
        # tearDown still cleans the shared manager; avoid touching the deleted dialog.
        self.dialog = ProxyManagerDialog(manager=self.manager)

    @unittest.skipUnless(os.name == "nt", "real Windows owned Job/Popen")
    def test_stop_closes_original_process_on_worker_and_updates_ui_on_gui(self):
        import ctypes
        from ctypes import wintypes
        real_popen = subprocess.Popen
        processes, closed_threads, native_closed = [], [], []
        source = Path(self.temp.name)
        marker = source / "owned-resumed.txt"
        def popen(args, **kwargs):
            process = real_popen([sys.executable, "-I", "-c",
                                  "from pathlib import Path;import sys,time;Path(sys.argv[1]).write_text('ready');time.sleep(60)",
                                  str(marker)], **kwargs)
            processes.append(process)
            return process
        def spawn(selected):
            directory = Path(tempfile.mkdtemp(dir=self.temp.name))
            with patch.object(core.subprocess, "Popen", side_effect=popen):
                owner = core._OwnedProcess.launch(directory / "unused.exe", directory, directory / "config.json")
            original_close = owner.close
            def close():
                closed_threads.append((threading.get_ident(), QThread.currentThread() == self.app.thread()))
                handle = int(owner.process._handle)
                original_close()
                kernel = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel.GetHandleInformation.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
                kernel.GetHandleInformation.restype = wintypes.BOOL
                flags = wintypes.DWORD()
                ctypes.set_last_error(0)
                valid = kernel.GetHandleInformation(wintypes.HANDLE(handle), ctypes.byref(flags))
                native_closed.append({"handle": handle, "valid_after_close": bool(valid),
                                      "last_error": ctypes.get_last_error()})
            owner.close = close
            return _Epoch(self.manager._counter + 1, selected, "http://synthetic:secret@127.0.0.1:12345", owner, directory)
        self.manager._spawn_epoch = spawn
        try:
            self.manager.start(node())
            self.wait(marker.exists)
            process = processes[0]
            original_handle = int(process._handle)
            self.dialog.stop_button.click()
            self.wait(lambda: self.dialog._worker is None)
            self.assertEqual(self.manager.state, "stopped")
            self.assertTrue(closed_threads)
            self.assertTrue(all(ident != threading.get_ident() and not same for ident, same in closed_threads))
            self.assertIsNotNone(process.returncode)
            self.assertTrue(process._handle.closed)
            self.assertEqual(native_closed, [{"handle": original_handle, "valid_after_close": False, "last_error": 6}])
            OWNED_PROCESS_RECEIPTS.append({"pid": process.pid, "original_handle": original_handle,
                                           "returncode": process.returncode, "reaped": process.poll() is not None,
                                           "original_handle_closed": process._handle.closed,
                                           "native_handle_observations": native_closed,
                                           "close_on_gui_thread": any(same for _, same in closed_threads)})
        finally:
            self.manager.shutdown()


if __name__ == "__main__":
    unittest.main()
