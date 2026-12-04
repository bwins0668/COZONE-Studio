"""Real Qt delivery and original-handle termination of temporary fake helpers."""
import sys
import time

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication
import pytest

from cozone.gui.path_preview_controller import PathPreviewController, helper_command
from tests import qt_helpers


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def pump(condition, seconds=3):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        QApplication.processEvents()
        if condition():
            return True
        time.sleep(.005)
    return bool(condition())


@pytest.fixture
def helper(og_tmp):
    from pathlib import Path
    script = og_tmp / "path-fake.py"
    script.write_text('''import sys, time
sys.path.insert(0, sys.argv[1])
from cozone.core.path_preview import ProbeRequest, ProbeResult, MAX_WIRE_BYTES
r = ProbeRequest.from_bytes(sys.stdin.buffer.read(MAX_WIRE_BYTES + 1))
if "slow" in r.path:
    time.sleep(10)
if "oversized" in r.path:
    sys.stdout.buffer.write(b"x" * (MAX_WIRE_BYTES + 100))
elif "wrong" in r.path:
    sys.stdout.buffer.write(ProbeResult("another", r.generation, r.description()).to_bytes())
else:
    sys.stdout.buffer.write(ProbeResult(r.request_id, r.generation, r.description(), reason="fake_complete").to_bytes())
sys.stdout.buffer.flush()
''', encoding="utf-8")
    return lambda: [sys.executable, "-I", "-B", str(script), str(Path(__file__).parents[1])]


@pytest.fixture
def controllers():
    made = []
    def create(**kwargs):
        controller = PathPreviewController(**kwargs)
        made.append(controller)
        return controller
    yield create
    for controller in made:
        controller.close()
    assert pump(lambda: all(not c.statistics()["thread_alive"] for c in made))
    assert all(c.statistics()["active"] == 0 for c in made)
    for controller in made:
        controller.deleteLater()
    qt_helpers.flush_deferred_deletes()


def test_default_description_and_unc_explicit_never_spawn(controllers):
    def forbidden():
        pytest.fail("lexical preview spawned helper")
    controller = controllers(command_factory=forbidden)
    received = []
    controller.result_ready.connect(received.append)
    controller.request(r"C:\not-opened", "平台 / 作者")
    assert pump(lambda: len(received) == 1)
    assert received[0].description.directory_state == "unchecked"
    controller.request(r"\\host.invalid\share", inspect_root=True)
    assert pump(lambda: len(received) == 2)
    assert controller.statistics()["started"] == 0
    assert not controller.statistics()["thread_alive"]


def test_real_helper_delivery_keeps_event_loop_responsive(controllers, helper):
    controller = controllers(command_factory=helper, deadline=1)
    received, ticks = [], []
    controller.result_ready.connect(received.append)
    timer = QTimer(controller)
    timer.setInterval(1)
    timer.timeout.connect(lambda: ticks.append(1))
    timer.start()
    generation = controller.request(r"C:\fast", inspect_root=True)
    assert pump(lambda: any(r.reason == "fake_complete" for r in received))
    timer.stop()
    assert ticks and all(r.generation == generation for r in received)
    assert controller.statistics()["started"] == 1
    assert pump(lambda: controller.statistics()["active"] == 0)


def test_deadline_kills_original_helper_and_reports_timeout(controllers, helper):
    controller = controllers(command_factory=helper, deadline=.15)
    received = []
    controller.result_ready.connect(received.append)
    controller.request(r"C:\slow", inspect_root=True)
    assert pump(lambda: controller.statistics()["active"] == 1)
    original_pid = controller.statistics()["pid"]
    assert original_pid
    assert pump(lambda: any(r.state == "timeout" for r in received))
    assert controller.statistics()["terminated"] == 1
    assert controller.statistics()["active"] == 0 and controller.statistics()["pid"] is None
    assert all(r.description.writable is None for r in received)


def test_cancel_rejects_initial_queued_and_late_process_result(controllers, helper):
    controller = controllers(command_factory=helper)
    received = []
    controller.result_ready.connect(received.append)
    controller.request(r"C:\slow", inspect_root=True)
    assert pump(lambda: controller.statistics()["active"] == 1)
    received.clear()
    started = time.perf_counter()
    controller.cancel()
    assert time.perf_counter() - started < .1
    assert pump(lambda: controller.statistics()["active"] == 0)
    QApplication.processEvents()
    assert received == [] and controller.statistics()["terminated"] == 1
    controller.request(r"C:\fast", inspect_root=True)
    assert pump(lambda: any(r.reason == "fake_complete" for r in received))


def test_many_edits_coalesce_latest_and_bound_processes(controllers, helper):
    controller = controllers(command_factory=helper)
    received = []
    controller.result_ready.connect(received.append)
    controller.request(r"C:\slow", inspect_root=True)
    assert pump(lambda: controller.statistics()["active"] == 1)
    received.clear()
    for number in range(60):
        controller.request(fr"C:\fast{number}", inspect_root=True)
        assert controller.statistics()["pending"] <= 1
    final_generation = controller.generation
    assert pump(lambda: any(r.reason == "fake_complete" for r in received))
    assert all(r.generation == final_generation for r in received)
    assert all(r.description.raw == r"C:\fast59" for r in received)
    assert controller.statistics()["max_active"] == 1
    # Superseded requests may launch before the next GUI edit, but never overlap.
    assert controller.statistics()["terminated"] >= 1


@pytest.mark.parametrize("name,reason", [("oversized", "response_too_large"), ("wrong", "stale_or_invalid_response")])
def test_invalid_helper_output_is_bounded_and_not_accepted(controllers, helper, name, reason):
    controller = controllers(command_factory=helper)
    received = []
    controller.result_ready.connect(received.append)
    controller.request("C:\\" + name, inspect_root=True)
    assert pump(lambda: any(r.state == "error" for r in received))
    assert received[-1].reason == reason


def test_close_never_waits_on_gui_and_drops_result(controllers, helper):
    controller = controllers(command_factory=helper)
    received = []
    controller.result_ready.connect(received.append)
    controller.request(r"C:\slow", inspect_root=True)
    assert pump(lambda: controller.statistics()["active"] == 1)
    received.clear()
    started = time.perf_counter()
    controller.close()
    assert time.perf_counter() - started < .1
    assert pump(lambda: not controller.statistics()["thread_alive"])
    assert not received
    assert controller.statistics()["active"] == 0
    with pytest.raises(RuntimeError, match="closed"):
        controller.request("C:\\")


def test_command_failure_reports_error_and_allows_next_request(controllers, helper):
    calls = []
    def command():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("temporary launcher failure")
        return helper()
    controller = controllers(command_factory=command)
    received = []
    controller.result_ready.connect(received.append)
    controller.request(r"C:\fast", inspect_root=True)
    assert pump(lambda: any(r.state == "error" for r in received))
    controller.request(r"C:\fast", inspect_root=True)
    assert pump(lambda: any(r.reason == "fake_complete" for r in received))


def test_qobject_deletion_cancels_helper_without_late_access(helper):
    controller = PathPreviewController(command_factory=helper)
    service = controller._service
    received = []
    controller.result_ready.connect(received.append)
    controller.request(r"C:\slow", inspect_root=True)
    assert pump(lambda: service.statistics()["active"] == 1)
    received.clear()
    controller.deleteLater()
    qt_helpers.flush_deferred_deletes()
    assert pump(lambda: not service.statistics()["thread_alive"])
    assert service.statistics()["active"] == 0
    assert received == []


def test_frozen_command_uses_original_executable_and_early_mode(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert helper_command() == [sys.executable, "--path-preview-helper"]
