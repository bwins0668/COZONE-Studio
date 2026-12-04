"""A release hint yields to real actions and is acknowledged only after a visible presentation."""
import pytest
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog

from cozone.core.settings import Settings
from cozone.gui import mw_safety as SAF
from cozone.gui.main_window import MainWindow
from tests import qt_helpers


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture
def visible_window(app, fresh_appdata, og_tmp, monkeypatch):
    # Exercise the real helper explicitly; unrelated startup hooks cannot acknowledge the hint before each action.
    monkeypatch.setattr(MainWindow, "_startup_hooks", lambda self: None)
    monkeypatch.setattr(SAF, "NEW_PLATFORMS_RETRY_MS", 10, raising=False)
    window = MainWindow(Settings(out_dir=str(og_tmp / "downloads"), check_updates=False,
                                 restore_tasks=False, minimize_to_tray=False))
    window.sched.set_paused(True)
    window.show()
    QApplication.processEvents()
    assert window.isVisible()
    yield window
    window._shutdown()
    window.hide()


def _acknowledged():
    return True if Settings.load().notified_v027 else None


@pytest.mark.parametrize("kind", ["restore", "feedback", "held"])
def test_a_visible_window_keeps_its_existing_feedback_and_actions(visible_window, kind):
    window = visible_window
    clicked = []
    if kind == "held":
        window.notify("账号需要验证", key="verify:instagram", actions=[("处理验证", lambda: clicked.append("verify"))])
    if kind == "feedback":
        window.notify("已添加 3 个链接", timeout_ms=4000)
    else:
        window.notify("资料库损坏，可恢复", key="local:library",
                      actions=[("一键恢复", lambda: clicked.append("restore"))])
    before = window.notices.current, window.notices.action_labels, window.notices.held_keys
    assert window.notices.isVisible()
    assert not window._new_platforms_hint()
    QTest.qWait(40)   # several retry ticks still yield to the real action or fresh feedback
    assert (window.notices.current, window.notices.action_labels, window.notices.held_keys) == before
    assert _acknowledged() is None and window._new_platforms_timer.isActive()
    if kind != "feedback":
        assert window.notices.trigger_action(0) and clicked == ["restore"]


def test_dismissing_busy_feedback_allows_the_deferred_visible_hint(visible_window):
    window = visible_window
    window.notify("已暂停队列", actions=[("继续", lambda: None)])
    assert not window._new_platforms_hint() and _acknowledged() is None
    window.notices.clear()
    QTest.qWait(60)
    assert window.notices.isVisible() and window.notices.current.startswith("这一版新增")
    assert _acknowledged() is not None and not window._new_platforms_timer.isActive()


@pytest.mark.parametrize("hidden", ["tray", "minimized"])
def test_a_hidden_window_waits_then_displays_once_without_a_sticky_notice(visible_window, hidden):
    window = visible_window
    window.hide() if hidden == "tray" else window.showMinimized()
    assert not window._new_platforms_hint() and _acknowledged() is None
    assert not any("这一版新增" in text for text in window.notices.texts())
    timer = window._new_platforms_timer
    for _ in range(3):
        assert not window._new_platforms_hint() and window._new_platforms_timer is timer
    window.showNormal()
    QTest.qWait(60)
    assert window.isVisible() and window.notices.isVisible() and window.notices.current.startswith("这一版新增")
    assert _acknowledged() is not None and not window.notices.sticky and not timer.isActive()
    assert window.notices._timer.isActive(), "the feature hint is transient"
    window.notices._expire()
    assert window.notices.current == "" and not window._new_platforms_hint()


def test_a_notify_call_that_did_not_present_the_hint_does_not_acknowledge_it(visible_window, monkeypatch):
    window = visible_window
    original = window.notify
    monkeypatch.setattr(window, "notify", lambda *args, **kwargs: None)
    assert not window._new_platforms_hint() and _acknowledged() is None
    assert not window.notices.current
    monkeypatch.setattr(window, "notify", original)
    QTest.qWait(60)
    assert window.notices.isVisible() and _acknowledged() is not None


def test_releasing_busy_feedback_retries_and_shutdown_cancels_pending_display(visible_window):
    window = visible_window
    window.notify("恢复任务后队列暂停", actions=[("继续队列", lambda: None)])
    assert not window._new_platforms_hint() and _acknowledged() is None
    timer = window._new_platforms_timer
    window._shutdown()
    assert not timer.isActive()
    window.notices.clear()
    QTest.qWait(40)
    assert not window._new_platforms_hint() and _acknowledged() is None


def test_a_modal_action_finishes_before_the_feature_hint(visible_window):
    window = visible_window
    dialog = QDialog(window)
    dialog.setModal(True)
    dialog.show()
    QApplication.processEvents()
    try:
        assert QApplication.activeModalWidget() is dialog
        assert not window._new_platforms_hint() and _acknowledged() is None
    finally:
        dialog.close()
    QTest.qWait(60)
    assert window.notices.current.startswith("这一版新增") and _acknowledged() is not None
