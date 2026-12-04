"""DRAFT: real fake-child ownership tests; fake replies never count as kernel evidence."""
from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import sys
import threading
import time

import pytest
from PySide6.QtCore import Qt, qInstallMessageHandler
from PySide6.QtWidgets import QApplication

from cozone.gui import path_preview_controller as transport
from cozone.gui.local_kernel_controller import LocalKernelController
from cozone.gui.platform_kernel_check import with_active_result
from tests import qt_helpers
from tests.test_v024_local_kernel_check import context, diagnostic_directory


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def pump(predicate, timeout=4):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        if predicate():
            return True
        time.sleep(.003)
    return bool(predicate())


@pytest.fixture
def helper(og_tmp):
    script = og_tmp / "only-fake-kernel-child.py"
    script.write_text('''import sys,time
from dataclasses import replace
sys.path.insert(0,sys.argv[1])
from cozone.core.local_kernel_check import *
r=LocalKernelCheckRequest.from_bytes(sys.stdin.buffer.read(MAX_WIRE_BYTES+1))
if "slow" in r.context.platform_key: time.sleep(20)
out=LocalKernelCheckResponse.failure(r,"unknown","fixture_transport_only")
if r.phase=="snapshot":
 observations=tuple(KernelObservation(k.name,"","builtin","fake-origin","a"*64,(LocalCallCheck("fake_source_snapshot","passed"),)) for k in r.context.kernels)
 out=replace(out,state="snapshot",observations=observations,record_sha256="f"*64)
if "wrong" in r.context.platform_key: out=replace(out,context_digest="e"*64)
sys.stdout.buffer.write(out.to_bytes());sys.stdout.buffer.flush()
''', "utf-8")
    return lambda: [sys.executable, "-I", "-B", "-X", "utf8", str(script), str(Path(__file__).parents[1])]


def _diagnostic(og_tmp, stage, **values):
    record = dict(stage=stage, time=time.perf_counter(), thread=threading.get_ident(), **values)
    with (diagnostic_directory(og_tmp) / "qt-lifecycle.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, ensure_ascii=True) + "\n")
        stream.flush()
    print("V024_QT_LIFECYCLE " + json.dumps(record, ensure_ascii=True), file=sys.stderr, flush=True)


@pytest.fixture
def qt_messages(og_tmp):
    # Pytest captures stderr until teardown; an actual native abort can prevent
    # it reaching the outer log. Persist Qt's original message independently,
    # then delegate to the prior handler, preserving Qt's native fatal action.
    path = diagnostic_directory(og_tmp) / "qt-messages.jsonl"
    previous = None

    def handler(mode, context, message):
        try:
            value = dict(mode=getattr(mode, "value", str(mode)), message=str(message),
                         file=getattr(context, "file", None), line=getattr(context, "line", None),
                         function=getattr(context, "function", None), thread=threading.get_ident())
            with path.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(value, ensure_ascii=True) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
        except Exception as error:
            # Observation errors are visible; do not replace Qt's own action.
            print("V024_QT_DIAGNOSTIC_ERROR " + type(error).__name__, file=sys.stderr, flush=True)
        finally:
            if previous is not None:
                previous(mode, context, message)
            else:
                sys.stderr.write(str(message) + "\n")
                sys.stderr.flush()

    previous = qInstallMessageHandler(handler)
    try:
        yield path
    finally:
        qInstallMessageHandler(previous)


@pytest.fixture
def controllers(og_tmp, qt_messages):
    made = []
    def create(**kwargs):
        result = LocalKernelController(**kwargs)
        made.append(result)
        return result
    yield create
    _diagnostic(og_tmp, "fixture-close-before", controllers=[item.statistics() for item in made])
    for controller in made:
        controller.close()
    _diagnostic(og_tmp, "fixture-event-pump-before", controllers=[item.statistics() for item in made])
    assert pump(lambda: all(not item.statistics()["thread_alive"] for item in made))
    _diagnostic(og_tmp, "fixture-event-pump-after", controllers=[item.statistics() for item in made])
    assert all(item.statistics()["active"] == 0 for item in made)
    for controller in made:
        controller.deleteLater()
    _diagnostic(og_tmp, "fixture-deferred-delete-before")
    qt_helpers.flush_deferred_deletes()
    _diagnostic(og_tmp, "fixture-deferred-delete-after")


def test_default_binding_has_no_stat_import_or_process(og_tmp, controllers, monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("display-only kernel context must not touch filesystem or processes")
    controller = controllers(command_factory=forbidden)
    received = []
    controller.result_ready.connect(received.append)
    expected = context(og_tmp)
    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", forbidden)
        controller.request(expected)
        assert pump(lambda: len(received) == 1)
    assert received[0].state == "unchecked" and controller.statistics()["started"] == 0
    assert not controller.statistics()["thread_alive"] and controller._timer.timerType() == Qt.PreciseTimer


def test_click_starts_original_handle_off_gui_and_source_change_rejects_late_result(og_tmp, controllers, helper, monkeypatch):
    real, spawned = transport.subprocess.Popen, []
    gui = threading.get_ident()
    def spawn(*args, **kwargs):
        spawned.append((threading.get_ident(), real(*args, **kwargs)))
        return spawned[-1][1]
    monkeypatch.setattr(transport.subprocess, "Popen", spawn)
    controller = controllers(command_factory=helper, deadline=3)
    got = []
    controller.result_ready.connect(got.append)
    old = context(og_tmp, "slow-original")
    controller.request(old, check=True)
    assert pump(lambda: bool(spawned))
    new = replace(old, platform_key="current", source_fingerprint="d" * 64)
    controller.set_context(new)
    controller.request(new, check=True)
    assert pump(lambda: any(item.platform_key == "current" and item.state == "unknown" for item in got), timeout=15)
    assert not any(item.platform_key == "slow-original" and item.state != "unchecked" for item in got)
    assert all(thread != gui for thread, _ in spawned)
    assert pump(lambda: all(process.poll() is not None for _, process in spawned), timeout=15)
    assert controller.statistics()["max_active"] == 1


def test_timeout_delayed_popen_seals_request_and_reaps_original_handle(og_tmp, controllers, helper, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    real, processes = transport.subprocess.Popen, []
    def delayed(*args, **kwargs):
        entered.set()
        release.wait(5)
        process = real(*args, **kwargs)
        processes.append(process)
        return process
    monkeypatch.setattr(transport.subprocess, "Popen", delayed)
    controller = controllers(command_factory=helper, deadline=.15)
    received = []
    controller.result_ready.connect(received.append)
    try:
        controller.request(context(og_tmp, "slow-launch"), check=True)
        assert pump(entered.is_set)
        assert pump(lambda: any(result.state == "timeout" for result in received))
        release.set()
        assert pump(lambda: bool(processes) and all(process.poll() is not None for process in processes))
        assert [item.state for item in received if item.state != "unchecked"] == ["timeout"]
    finally:
        release.set()


def test_wrong_context_is_not_accepted_and_close_is_nonblocking(og_tmp, controllers, helper):
    controller = controllers(command_factory=helper, deadline=.4)
    got = []
    controller.result_ready.connect(got.append)
    controller.request(context(og_tmp, "wrong-context"), check=True)
    assert pump(lambda: any(item.state == "error" for item in got))
    controller.request(context(og_tmp, "slow-close"), check=True)
    assert pump(lambda: controller.statistics()["active"] == 1)
    started = time.monotonic()
    controller.close()
    assert time.monotonic() - started < .1
    assert pump(lambda: not controller.statistics()["thread_alive"]) and controller.statistics()["active"] == 0


def test_one_click_uses_snapshot_then_pinned_call_and_display_never_launches_either(og_tmp, controllers, helper):
    controller = controllers(command_factory=helper, deadline=2)
    got = []
    controller.result_ready.connect(got.append)
    controller.request(context(og_tmp, "two-stages"))
    assert pump(lambda: got) and controller.statistics()["started"] == 0
    controller.request(context(og_tmp, "two-stages"), check=True)
    assert pump(lambda: any(item.state == "unknown" for item in got))
    assert controller.statistics()["started"] == 2 and controller.statistics()["max_active"] == 1
    assert not any(item.state == "passed" for item in got), "fake transport replies are never actual kernel evidence"


def test_actual_call_status_never_promotes_unknown_offline_capabilities(og_tmp):
    from cozone.core.local_kernel_check import KernelObservation, LocalCallCheck, LocalKernelCheckRequest, LocalKernelCheckResponse
    request = LocalKernelCheckRequest("active", 1, context(og_tmp, kernels=("gallery_dl",)), True)
    response = replace(LocalKernelCheckResponse.failure(request, "passed", "local_calls"), observations=(
        KernelObservation("gallery_dl", "fixture", "builtin", "fixture-origin", "a" * 64,
                          (LocalCallCheck("transport_fixture", "passed"),)),))
    view = dict(key="local-fixture", kernel_state="unknown", capabilities=(dict(name="download", value="未验证"),),
                evidence=(), kernel_reason="没有可信离线回执")
    shown = with_active_result(view, response)
    assert shown["kernel_state"] == "unknown" and shown["capabilities"] == view["capabilities"]
    assert shown["evidence"][-1]["value"] == "实际本地调用通过"


def test_click_binding_uses_real_transport_and_keeps_passive_unknown(og_tmp, controllers, helper):
    from cozone.gui.platform_support import PlatformSupportDialog
    from cozone.gui.platform_kernel_check import PlatformKernelBinding

    dialog = PlatformSupportDialog()
    controller = controllers(command_factory=helper, deadline=2)
    cached = dict(key="binding", label="本机示例", summary="离线证据仍未知", capabilities=(),
                  accepted_links=(), refused_links=(), evidence=(), kernel_version="?", kernel_state="unknown",
                  kernel_reason="没有可信离线回执", advice=(), can_check=False)
    binding = PlatformKernelBinding(dialog, controller, context_factory=lambda key: context(og_tmp, key),
                                    view_factory=lambda key: cached)
    try:
        binding.refresh_context("binding")
        assert dialog.check_button.isEnabled() and controller.statistics()["started"] == 0
        dialog.check_button.click()
        assert pump(lambda: controller.statistics()["started"] == 2 and not controller.busy)
        assert pump(lambda: any("主动本地接口检查" in dialog.table.item(row, 1).text()
                               for row in range(dialog.table.rowCount())))
        assert "未核实" in dialog.kernel_status.text()
    finally:
        _diagnostic(og_tmp, "binding-dialog-close-before", shown=dialog.isVisible(),
                    binding_closed=binding._closed, controller=controller.statistics())
        dialog.close()
        _diagnostic(og_tmp, "binding-dialog-close-after", binding_closed=binding._closed,
                    controller=controller.statistics())


def test_binding_rechecks_cached_source_before_queued_result_paints(og_tmp, controllers, helper):
    from cozone.gui.platform_support import PlatformSupportDialog
    from cozone.gui.platform_kernel_check import PlatformKernelBinding

    dialog = PlatformSupportDialog()
    controller = controllers(command_factory=helper, deadline=2)
    cached = dict(key="binding-change", label="本机示例", summary="缓存来源改变", capabilities=(),
        accepted_links=(), refused_links=(), evidence=(), kernel_version="?", kernel_state="unknown",
        kernel_reason="没有可信离线回执", advice=(), can_check=False)
    owner_context = [context(og_tmp, "binding-change")]
    binding = PlatformKernelBinding(dialog, controller, context_factory=lambda key: owner_context[0],
                                    view_factory=lambda key: cached)
    try:
        binding.refresh_context("binding-change")
        dialog.check_button.click()
        # Publish cached metadata without notifying binding: its delivery guard
        # must still reject an older result, not rely only on a prior refresh.
        owner_context[0] = replace(owner_context[0], source_fingerprint="e" * 64)
        assert pump(lambda: controller.context == owner_context[0] and not controller.busy)
        assert not any("主动本地接口检查" in dialog.table.item(row, 1).text()
                       for row in range(dialog.table.rowCount()))
        assert dialog.check_button.isEnabled()
    finally:
        dialog.close()


def test_settings_default_check_is_actionable_and_closing_owns_its_transport(og_tmp, helper, monkeypatch):
    from cozone.core.settings import Settings
    from cozone.gui import settings_dialog as settings_module
    from cozone.gui import local_kernel_controller as kernel_module

    monkeypatch.setattr(kernel_module, "helper_command", helper)
    monkeypatch.setattr(settings_module, "yt_solver_text", lambda: ("未执行本地检查", False))
    cached = dict(label="本机示例", summary="测试显示", capabilities=(), accepted_links=(),
        refused_links=(), evidence=(), kernel_version="?", kernel_state="unknown",
        kernel_reason="没有可信离线回执", advice=(), can_check=False)
    settings = Settings(out_dir=str(og_tmp / "downloads"), check_updates=False, restore_tasks=False)
    window = settings_module.SettingsDialog(settings, tab="platforms",
        support_provider=lambda key: {**cached, "key": key},
        support_context_provider=lambda key: context(og_tmp, key))
    controller = None
    try:
        window.show()
        window._matrix_support("youtube")
        support = window._support_dialog
        controller = window._support_controller
        assert support.check_button.isEnabled() and controller.statistics()["started"] == 0
        support.check_button.click()
        assert pump(lambda: controller.statistics()["started"] == 2 and not controller.busy)
        assert any("主动本地接口检查" in support.table.item(row, 1).text()
                   for row in range(support.table.rowCount()))
        window.close()
        assert pump(lambda: controller.statistics()["closed"] and not controller.statistics()["thread_alive"])
        assert controller.statistics()["active"] == 0
    finally:
        window.close()
        if controller is not None:
            controller.close()
            assert pump(lambda: not controller.statistics()["thread_alive"])


def test_settings_default_packaged_details_expose_examples_and_own_reason(og_tmp, helper, monkeypatch):
    from cozone.core.settings import Settings
    from cozone.gui import settings_dialog as settings_module
    from cozone.gui import local_kernel_controller as kernel_module
    from cozone.gui.platform_support_provider import APP_REVIEWED_SUMMARY_SHA256

    monkeypatch.setattr(kernel_module, "helper_command", helper)
    monkeypatch.setattr(settings_module, "yt_solver_text", lambda: ("未执行本地检查", False))
    window = settings_module.SettingsDialog(
        Settings(out_dir=str(og_tmp / "downloads"), check_updates=False, restore_tasks=False), tab="platforms",
        support_context_provider=lambda key: context(og_tmp, key))
    controller = None
    try:
        window.show()
        window._matrix_support("threads")
        assert window._support_controller is None and not window._support_dialog.check_button.isEnabled()
        own = window._support_snapshot("threads")
        assert own.accepted_links and own.refused_links
        assert any("自带引擎" in item.detail for item in own.evidence)
        window._matrix_support("youtube")
        controller = window._support_controller
        youtube = window._support_snapshot("youtube")
        assert youtube.accepted_links and youtube.refused_links and youtube.can_check
        assert window._support_default_provider.identity("youtube")["evidence_sha256"] == APP_REVIEWED_SUMMARY_SHA256
        assert controller.statistics()["started"] == 0
        window._support_dialog.check_button.click()
        assert pump(lambda: controller.statistics()["started"] == 2 and not controller.busy)
        assert any("主动本地接口检查" in window._support_dialog.table.item(row, 1).text()
                   for row in range(window._support_dialog.table.rowCount()))
    finally:
        window.close()
        if controller is not None:
            controller.close()
            assert pump(lambda: not controller.statistics()["thread_alive"])
