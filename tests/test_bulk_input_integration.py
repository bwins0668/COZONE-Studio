"""Large paste uses a worker; input bounds and legacy persistence stay honest."""
from __future__ import annotations

import json
import time

import pytest
from PySide6.QtCore import QMimeData
from PySide6.QtGui import QTextCursor

from cozone.core.settings import Settings, tasks_file
from cozone.gui.bulk_input import LinkInput, preview_source
from cozone.gui.main_window import MainWindow
from tests import qt_helpers


@pytest.fixture(scope="module")
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture
def window(app, fresh_appdata, tmp_path, monkeypatch):
    settings = Settings(out_dir=str(tmp_path / "downloads"), check_updates=False,
                        restore_tasks=False, minimize_to_tray=False, auto_update_kernel=False,
                        health_probe=False, use_system_proxy=False, watch_clipboard=False, autostart=False)
    window = MainWindow(settings)
    window.sched.paused = True
    monkeypatch.setattr(window, "_bulk_approve", lambda batch: True)
    yield window
    window._shutdown()
    window.hide()


def wait_until(app, pred, timeout=8):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        app.processEvents()
        if pred():
            return True
        time.sleep(0.01)
    return bool(pred())


def test_paste_bound_rejects_whole_change_without_truncation(app, monkeypatch):
    import cozone.gui.bulk_input as mod
    monkeypatch.setattr(mod, "MAX_PASTE_LINES", 3)
    editor = LinkInput()
    messages = []
    editor.rejected.connect(messages.append)
    assert editor.append_text("https://instagram.com/a/\nhttps://instagram.com/b/\nhttps://instagram.com/c/")
    before = editor.toPlainText()
    assert not editor.append_text("https://instagram.com/d/")
    assert editor.toPlainText() == before and messages
    # (v0.16: the button and the 更多 entry are both called 「批量导入…」)
    assert "用「批量导入…」导入 TXT/CSV" in messages[-1] and "批量管理 →" not in messages[-1], messages
    monkeypatch.setattr(mod, "MAX_PASTE_CHARS", 10)
    assert not editor.accepts_text("x" * 11)
    assert messages[-1] == "粘贴内容超过字符上限，请点「批量导入…」导入 TXT/CSV。原内容已保留。"
    cursor = editor.textCursor()
    cursor.select(QTextCursor.Document)
    editor.setTextCursor(cursor)
    mime = QMimeData()
    mime.setText("😀\nnew")
    editor.insertFromMimeData(mime)
    assert editor.toPlainText() == "😀\nnew"
    editor.close()


def test_large_preview_reads_only_sample_blocks(app, monkeypatch):
    editor = LinkInput()
    small = "\n".join(f"https://instagram.com/preview_{i}/" for i in range(1000))
    editor.setPlainText(small)
    text, count = preview_source(editor)
    assert text == small and count == 0  # <=64KiB exact preview, regardless of physical line count
    editor.setPlainText("\n".join(f"https://instagram.com/preview_{i}/" for i in range(6000)))
    monkeypatch.setattr(editor, 'toPlainText', lambda: pytest.fail('large preview read the whole document'))
    text, count = preview_source(editor)
    assert count == 6000 and len(text.splitlines()) == 6
    editor.close()


def test_real_main_window_import_and_separate_persistence(app, window):
    text = "\n".join(f"https://instagram.com/queued_bulk_{i}/" for i in range(205))
    window.input.setPlainText(text)
    window._preview_links()  # v0.18 typing is debounced; an explicit preview remains synchronous
    assert "转入批量导入" in window._preview_full          # (v0.17: counted by links: 205 of them)
    window._add_tasks()
    assert window.input.toPlainText() == text  # request ownership is not durable completion
    assert wait_until(app, lambda: not window.input.toPlainText() and window._bulk_store.counts()["claimed"] > 0)
    assert len(window.sched.tasks) <= 200
    assert window._bulk_store.counts()["pending"] + window._bulk_store.counts()["claimed"] == 205
    dialog = window._bulk_dialog
    assert dialog.wait_idle(5)
    assert dialog.item_table.rowCount() <= 100
    window._save_tasks(force=True)
    assert json.loads(tasks_file().read_text("utf-8")) == []
    # v0.16: only a row in the main list makes a pasted link 「已在队列中」; one that waits in the bulk queue does not
    resident = next(iter(window._bulk_dispatcher.resident.values()))
    assert window._bulk_has_active(resident.url)
    assert not window._bulk_has_active("https://www.instagram.com/queued_bulk_204/")
    assert len(window._bulk_dispatcher.task_ids) <= 4          # (Instagram: at most max(4, 2 x 1) resident rows)


def test_media_selection_repaired_before_resuming_batch(app, window):
    window.cb_img.setChecked(False)
    window.cb_vid.setChecked(False)
    window.cb_audio.setChecked(False)
    window.cb_documents.setChecked(False)
    template = window._bulk_defaults()
    batch = window._bulk_store.import_text("https://instagram.com/media_selection_fix/", template)
    assert batch["status"] == "paused"
    window.cb_img.setChecked(True)
    window._bulk_action(batch["id"], "resume")
    assert wait_until(app, lambda: bool(window._bulk_dispatcher.task_ids))
    st = next(iter(window.sched.tasks.values()))
    assert st.spec.options.images and not st.spec.options.videos
