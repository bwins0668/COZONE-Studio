"""Timing-A counterexamples: repeated startup holds and the explicit pre-removal subscription backup."""
import json
import time
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication, QWidget

from cozone.core import durable
from cozone.core.subscriptions import SubscriptionStore
from cozone.gui.mw_bulk import BulkMixin, HELD_KEY
from cozone.gui.notice_bar import NoticeBar
from tests import qt_helpers


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture
def held_window(app):
    class Window(BulkMixin, QWidget):
        def __init__(self):
            super().__init__()
            self.notices = NoticeBar(self)
            self.calls = []
            self._bulk_held = {"one": 3}
            self._bulk_dialog = None
            self._bulk_dispatcher = SimpleNamespace(resume_held=lambda: None, action=lambda *a, **k: None)
            self.cb_img = self.cb_vid = SimpleNamespace(isChecked=lambda: True)
            self._bulk_store = SimpleNamespace(_generation=0, get_batch=lambda batch: {'id': batch})

        def notify(self, text, **options):
            self.calls.append((text, options))
            self.notices.push(text, **options)

        def _open_bulk(self):
            return None

        def _bulk_approve(self, batch):
            return True
    window = Window()
    yield window
    window.close()
    window.deleteLater()


def approval_finished(window, timeout=3):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        QApplication.processEvents()
        if getattr(window, '_bulk_approval_worker', None) is None:
            return True
        time.sleep(.005)
    return False


@pytest.mark.parametrize("first", ["startup", "event"])
def test_the_same_hold_snapshot_is_published_once_in_either_order(held_window, first):
    window = held_window
    def event():
        window._bulk_updated({"startup_held": {"one": 3}})
    (window._bulk_startup if first == "startup" else event)()
    (event if first == "startup" else window._bulk_startup)()
    assert len(window.calls) == 1
    assert window.notices.count_of(HELD_KEY) == 1
    assert window.notices.action_labels == ["继续批量下载（3 条待处理）", "批量管理"]


def test_changed_hold_counts_update_actions_but_an_identical_refresh_does_not(held_window):
    window = held_window
    window._bulk_startup()
    window._bulk_updated({"startup_held": {"one": 5}})
    window._bulk_updated({"startup_held": {"one": 5}})
    assert len(window.calls) == 2
    assert window.notices.current == "上次没下完的批量任务已暂停：还有 5 条待处理。"
    assert window.notices.action_labels[0] == "继续批量下载（5 条待处理）"
    assert not any("×" in line for line in window.notices.all_lines())


def test_dismissal_is_respected_but_a_different_batch_with_the_same_count_is_new(held_window):
    window = held_window
    window._bulk_startup()
    window.notices.clear()
    window._bulk_updated({"startup_held": {"one": 3}})
    assert len(window.calls) == 1 and not window.notices.current
    window._bulk_updated({"startup_held": {"two": 3}})
    assert len(window.calls) == 2 and window.notices.action_labels[0] == "继续批量下载（3 条待处理）"


def test_resuming_one_batch_refreshes_the_remaining_count_and_action(held_window):
    window = held_window
    window._bulk_held = {"one": 2, "two": 3}
    window._bulk_startup()
    window._bulk_action("one", "resume")
    assert approval_finished(window)
    assert window._bulk_held == {"two": 3} and len(window.calls) == 2
    assert window.notices.action_labels[0] == "继续批量下载（3 条待处理）"


def test_a_numbered_hold_notice_reloads_without_a_false_multiplication(held_window, og_tmp):
    window = held_window
    path = og_tmp / "notices.json"
    window.notices.attach_store(path)
    window._bulk_startup()
    window._bulk_updated({"startup_held": {"one": 5}})
    assert len(window.calls) == 2 and window.notices.flush()
    saved = json.loads(path.read_text("utf-8"))["entries"]
    assert all(row["count"] == 1 and "counted" not in row for row in saved)
    new = NoticeBar()
    try:
        new.attach_store(path)
        assert any("还有 5 条待处理" in line for line in new.all_lines())
        assert not any("×" in line for line in new.all_lines())
    finally:
        new.close()
        new.deleteLater()


@pytest.mark.parametrize("reset", ["empty", "continue", "resume"])
def test_a_cleared_hold_can_be_announced_again_when_it_really_returns(held_window, reset):
    window = held_window
    window._bulk_startup()
    if reset == "empty":
        window._bulk_updated({"startup_held": {}})
    elif reset == "continue":
        assert window.notices.trigger_action(0)
    else:
        window._bulk_action("one", "resume")
        assert approval_finished(window)
    assert not window._bulk_held and not window.notices.sticky
    window._bulk_updated({"startup_held": {"one": 3}})
    window._bulk_updated({"startup_held": {"one": 3}})
    assert len(window.calls) == 2 and window.notices.action_labels[0] == "继续批量下载（3 条待处理）"


def _store(og_tmp):
    store = SubscriptionStore(og_tmp / "subscriptions.json")
    for name in ("alpha", "beta", "gamma"):
        store.add("https://www.instagram.com/" + name + "/")
    return store


def test_undo_keeps_the_exact_pre_removal_backup(og_tmp):
    store = _store(og_tmp)
    original = store.path.read_bytes()
    assert store.remove([store.items[1].key]) == 1 and store.backup_path.read_bytes() == original
    assert store.undo_remove() == 1 and store.path.read_bytes() == original
    assert store.backup_path.read_bytes() == original


def test_later_saves_do_not_replace_the_last_removal_backup(og_tmp):
    store = _store(og_tmp)
    original = store.path.read_bytes()
    assert store.remove([store.items[1].key]) == 1
    store.rename(store.items[0].key, "edited after removal")
    assert store.backup_path.read_bytes() == original
    restored = SubscriptionStore.load(store.path)
    restored.rename(restored.items[0].key, "edited after restart")
    assert restored.backup_path.read_bytes() == original
    current = store.path.read_bytes()
    assert restored.remove([restored.items[0].key]) == 1
    assert restored.backup_path.read_bytes() == current, "only a new explicit removal replaces this snapshot"


def test_a_failed_undo_save_cannot_destroy_the_pre_removal_backup(og_tmp, monkeypatch):
    store = _store(og_tmp)
    original = store.path.read_bytes()
    store.remove([store.items[1].key])
    removed = store.path.read_bytes()
    def denied(*args, **kwargs):
        raise PermissionError("synthetic replace refusal")
    monkeypatch.setattr(durable, "_replace", denied)
    assert store.undo_remove() == 1 and store.save_failed
    assert store.path.read_bytes() == removed and len(json.loads(removed)) == 2
    assert store.backup_path.read_bytes() == original
