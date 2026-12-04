"""First start through real admission/worker/file events; no real platform or account traffic."""
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QDesktopServices
from PySide6.QtTest import QTest

from cozone.core import scheduler as S
from cozone.core.models import TaskSpec
from cozone.core.input_analysis import AdmissionItem, AdmissionReceipt, SourceRef
from cozone.core.settings import Settings
from tests import qt_helpers
from test_v018_e2e import world as _world, pump, describe
from test_pinterest_engine import PIN, response as pin_response

world = _world


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture
def bt_open():
    """v0.44: the BT path-presentation contract predates the retirement; opt this test back into the open gate."""
    from cozone.core import bt_policy

    bt_policy.override_bt_enabled(True)
    yield
    bt_policy.override_bt_enabled(None)


def test_first_keyboard_start_opens_only_a_real_new_result_and_requeue_has_no_fake_file(world, monkeypatch):
    server = world.server
    image = b"\xff\xd8" + b"real first result" * 64
    server.add_json("www.pinterest.com", "/resource/PinResource/get/", pin_response(PIN))
    server.add("cdn.example.test", "/pin.jpg", image)
    window = world.start(use_system_proxy=False)
    window.resize(1000, 600)
    window.show()
    window.activateWindow()
    assert pump(lambda: getattr(window, "_bulk_initial_summary_received", False))
    window._refresh_input_coach()
    assert not window.input_experience.coach.isHidden()
    assert not window.input_experience.open_result.isEnabled()
    with monkeypatch.context() as preview:
        preview.setattr(Settings, "cookie_spec", lambda *_a, **_k: pytest.fail("passive preview read Cookie choice"))
        world.paste(window, "https://www.pinterest.com/pin/123/")
        QTest.qWait(200)
        assert not server.hits
        assert window.input_experience.analysis.counts.get("ready") == 1
    window.input.setFocus()
    QTest.keyClick(window.input, Qt.Key_Return, Qt.ControlModifier)
    assert pump(lambda: window._experience_receipt is not None)
    receipt = window._experience_receipt
    assert len(receipt.task_ids) == 1 and receipt.items[0].status == "added"
    state = window.sched.tasks[receipt.task_ids[0]]
    assert pump(lambda: state.status == S.DONE and window.input_experience.open_result.isEnabled(), 30), describe([state])
    output = Path(window.s.out_dir) / "pinterest/alice/20260103_123_1.jpg"
    assert output.read_bytes() == image and window._experience_saved_path == str(output)
    assert Settings.load().onboarding_state == "done"
    opened = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda value: opened.append(value.toLocalFile()) or True)
    window.set_workspace("capture", focus=True)
    window.input_experience.more_scroll.ensureWidgetVisible(window.input_experience.open_result)
    QTest.qWait(10)
    QTest.mouseClick(window.input_experience.open_result, Qt.LeftButton)
    assert [Path(value) for value in opened] == [output.parent]

    # A new explicit start reuses the completed task identity. An old queued file notification must not
    # become the second start's "new file" result, even though this is the same TaskState object.
    world.paste(window, "https://www.pinterest.com/pin/123/")
    window.input.setFocus()
    QTest.keyClick(window.input, Qt.Key_Return, Qt.ControlModifier)
    assert pump(lambda: window._experience_receipt.intent_id != receipt.intent_id)
    current = window._experience_receipt
    assert current.task_ids == receipt.task_ids and current.items[0].status == "requeued"
    assert window.sched.tasks[state.id] is state
    window.bridge.input_file_saved.emit(state.id, receipt.intent_id, "ok", str(output))
    QTest.qWait(20)
    assert pump(lambda: state.status == S.DONE, 30), describe([state])
    assert output.read_bytes() == image
    assert not window._experience_saved_path and not window.input_experience.open_result.isEnabled()
    assert len(opened) == 1


def test_withdraw_then_same_id_admission_ignores_queued_old_task_signal(world):
    window = world.start()
    window.sched.set_paused(True)
    spec = TaskSpec(url="https://x.com/example/status/123", platform="x", kind="single",
                    out_dir=window.s.out_dir)
    old = window.sched.try_add(spec, intent_id="old")
    assert pump(lambda: window.model.rowCount() == 1)
    assert window.sched.withdraw_queued({old.id: old}, intent_id="old") == (old.id,)
    window.model.remove_ids({old.id})
    # This queued event can survive removal; the same ID now belongs to another object/admission.
    window.bridge.changed.emit(old)
    current = window.sched.try_add(spec, intent_id="new")
    assert current is not old and current.id == old.id
    assert pump(lambda: window.model.rowCount() == 1)
    QTest.qWait(20)
    assert window.model.rows[0] is current


def test_bt_preview_and_receipt_show_the_configured_then_actual_pinned_root(bt_open, world, monkeypatch):
    from cozone.core import torrent_meta as TM
    window = world.start(bt_dir=str(world.tmp / "dedicated-bt"))
    window.sched.set_paused(True)
    monkeypatch.setattr(TM, "keeps_root", lambda *_a, **_k: pytest.fail("path presentation probed the target"))
    url = "magnet:?xt=urn:btih:" + "a" * 40
    world.paste(window, url)
    assert window.input_experience.path.text() == window.s.bt_root()
    assert "续传" in window.input_experience.path_note.text()
    pinned = str(world.tmp / "old-pinned-root")
    state = window.sched.try_add(TaskSpec(url, "bt", "single", pinned), intent_id="pinned")
    receipt = AdmissionReceipt("pinned", (AdmissionItem("one", SourceRef("input"), url,
                                                       "added", task_id=state.id),), (state.id,))
    window._input_receipt_received(receipt)
    assert window.input_experience.path.text() == pinned
    assert "实际任务" in window.input_experience.path_note.text()
    other = window.sched.try_add(TaskSpec("https://x.com/example/status/456", "x", "single", window.s.out_dir),
                                 intent_id="pinned")
    window._input_receipt_received(AdmissionReceipt("pinned", receipt.items, (state.id, other.id)))
    note = window.input_experience.path_note.text()
    assert "多个保存位置" in note and pinned in note and window.s.out_dir in note


def test_escape_closes_explicit_help_and_returns_to_the_visible_editor(world):
    window = world.start(use_system_proxy=False)
    window.resize(1000, 480)
    window.show()
    window.activateWindow()
    window._show_input_help()
    panel = window.input_experience
    assert pump(lambda: panel.help_button.hasFocus() and not panel.coach.isHidden())
    QTest.keyClick(panel.help_button, Qt.Key_Escape)
    assert pump(lambda: panel.coach.isHidden() and window.input.hasFocus(), 1)
    assert not window.input.visibleRegion().isEmpty()
    assert not window.sched.tasks and not world.server.hits


def test_open_log_remains_fully_visible_when_real_initial_summary_shows_help_later(world, monkeypatch):
    from cozone.core.bulk_dispatch import BulkDispatcher
    report = BulkDispatcher._report
    monkeypatch.setattr(BulkDispatcher, "_report", lambda _self: None)
    window = world.start(use_system_proxy=False)
    window.resize(1000, 640)
    window.show()
    window.activateWindow()
    assert not window._bulk_initial_summary_received
    window._set_log_open(True)
    assert pump(lambda: window.log.hasFocus())
    assert window.input_experience.coach.isHidden()
    monkeypatch.setattr(BulkDispatcher, "_report", report)
    window._bulk_dispatcher.wake()
    assert pump(lambda: window._bulk_initial_summary_received and not window.input_experience.coach.isHidden())
    assert pump(lambda: window.log.visibleRegion().boundingRect().height() == window.log.height(), 2), (
        window.log.visibleRegion(), window.log.rect(), window.body_scroll.verticalScrollBar().value())
    assert window.log.hasFocus() and not window.sched.tasks and not world.server.hits
