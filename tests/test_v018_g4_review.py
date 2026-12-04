"""Independent adversarial checks of G4: archive failure, long waiting reasons and keyboard access."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication, QDialogButtonBox, QLabel, QMainWindow
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtGui import QPalette

from cozone.core import scheduler as S
from cozone.core import run_summary as RS
from cozone.core.settings import tasks_file
from cozone.gui import mw_tasks
from cozone.gui import login_dialog as LD
from cozone.gui import task_archive as TA
from cozone.core.settings import Settings, login_cookie_file
from cozone.core.subscriptions import SubscriptionStore
from cozone.gui.subscriptions_dialog import SubscriptionsDialog
from cozone.gui import subscriptions_dialog as SUB_UI
from cozone.gui import settings_dialog as SD
from cozone.core.settings import app_dir
from cozone.gui.facets import Facet, FacetModel
from cozone.gui import facets as FM
from cozone.gui import theme
from cozone.gui.notice_bar import NoticeBar
from cozone.gui.status_strip import StatusStrip
from test_task_archive import make_window as archive_window, _task  # noqa: F401
from tests import qt_helpers


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture
def make_window(request):
    return request.getfixturevalue("archive_window")


def shot(widget, name):
    output = os.environ.get("OG_REVIEW_OUT")
    if output:
        target = Path(output)
        target.mkdir(parents=True, exist_ok=True)
        assert widget.grab().save(str(target / name))


def test_archive_failure_during_clear_keeps_the_task(make_window, monkeypatch):
    window = make_window()
    state = _task(window, 1, S.DONE, time.time())
    monkeypatch.setattr(mw_tasks, "append_archive", lambda rows: 0)
    window.show()
    QApplication.processEvents()
    result = window._clear_finished(ask=False)
    QApplication.processEvents()
    shot(window, "03-archive-clear-failure.png")
    assert result == 0 and state.id in window.sched.tasks, "a failed archive must not remove the only task record"


def test_archive_failure_during_save_keeps_records_in_tasks_json(make_window, monkeypatch):
    window = make_window(archive_keep=1)
    states = [_task(window, n, S.DONE, time.time() - n) for n in (1, 2)]
    monkeypatch.setattr(mw_tasks, "append_archive", lambda rows: 0)
    window._save_tasks(force=True)
    data = json.loads(tasks_file().read_text("utf-8"))
    assert {d["spec"]["id"] for d in data} == {st.id for st in states}


def test_resumed_queue_cannot_resurrect_old_restore_pause_notice(make_window):
    window = make_window()
    window._set_paused(True)
    window._restore_notice([], 1, False)
    previous = window._restore_hint
    assert previous and window.notices.sticky == previous
    window._set_paused(False)
    assert previous != window.notices.sticky


def test_sites_domain_cooling_does_not_hide_platform_pause_badge(make_window, monkeypatch):
    window = make_window()
    state = _task(window, 1, S.QUEUED, 0)
    state.spec.platform, state.spec.url = "sites", "https://public.example/post/1"
    window.model.upsert(state)
    monkeypatch.setattr(window, "_platform_states", lambda **kwargs: {"sites": ("paused", None)})
    monkeypatch.setattr(window, "_site_states", lambda: {"public.example": {"state": "cooldown", "until": time.time() + 90}})
    window._recount_chips()
    facet = next(item for item in window.platform_facets.facets() if item.key == "sites")
    assert "暂停" in facet.badge
    assert "public.example" in facet.tooltip and "冷却至" in facet.tooltip


def test_backup_task_restore_requires_explicit_confirmation_after_two_restarts(make_window):
    first = make_window()
    state = _task(first, 1, S.QUEUED, 0)
    path = tasks_file()
    path.with_suffix(".json.bak").write_text(json.dumps([state.to_dict()]), encoding="utf-8")
    path.write_text("corrupt fixture", encoding="utf-8")
    first.unattended = True
    first.sched.set_paused(False)
    first._restore_tasks()
    assert first.sched.paused
    first._save_tasks(force=True)
    for _ in range(2):
        next_window = make_window()
        next_window.unattended = True
        next_window.sched.set_paused(False)
        next_window._restore_tasks()
        assert next_window.sched.paused, "unconfirmed backup cannot silently resume on --tray restart"
        next_window._save_tasks(force=True)
    next_window._set_paused(False)
    assert not next_window.sched.paused
    assert not next_window._restore_review_file().exists()
    confirmed = make_window()
    confirmed.unattended = True
    confirmed.sched.set_paused(False)
    confirmed._restore_tasks()
    assert not confirmed.sched.paused


def test_backup_review_marker_write_failure_keeps_backup_as_source(make_window, monkeypatch):
    window = make_window()
    state = _task(window, 1, S.QUEUED, 0)
    path = tasks_file()
    backup = path.with_suffix(".json.bak")
    backup.write_text(json.dumps([state.to_dict()]), encoding="utf-8")
    original = backup.read_bytes()
    path.write_text("invalid fixture", encoding="utf-8")
    marker = window._restore_review_file()
    real_write = mw_tasks.durable.atomic_write_text
    def write(target, *args, **kwargs):
        if target == marker:
            raise PermissionError("fixture marker locked")
        return real_write(target, *args, **kwargs)
    monkeypatch.setattr(mw_tasks.durable, "atomic_write_text", write)
    for current in (window, make_window()):
        current.unattended = True
        current.sched.set_paused(False)
        current._restore_tasks()
        assert current.sched.paused
        current._save_tasks(force=True)
        assert not path.exists() and backup.read_bytes() == original


def test_backup_review_marker_cannot_be_cleared_without_durable_confirmation(make_window, monkeypatch):
    window = make_window()
    marker = window._restore_review_file()
    marker.write_text('{"needs_review":true}', encoding="utf-8")
    assert window._load_restore_review()
    real_unlink = Path.unlink
    def unlink(path, *args, **kwargs):
        if path == marker:
            raise PermissionError("fixture marker locked")
        return real_unlink(path, *args, **kwargs)
    monkeypatch.setattr(Path, "unlink", unlink)
    window._set_paused(False)
    assert window.sched.paused and window._restore_review_pending and marker.exists()


def test_success_summary_balloon_does_not_open_empty_attention_filter(make_window, monkeypatch):
    window = make_window()
    window.s.tray_notify = True
    monkeypatch.setattr(window, "_tray_message", lambda *args, **kwargs: None)
    window._run_finished(SimpleNamespace(needs=0, text="本轮任务：完成1个"))
    assert window._tray_route != "attention"


def test_remove_before_summary_tick_remembers_final_result(make_window):
    window = make_window()
    state = _task(window, 1, S.RUNNING, None)
    state.started = 1
    tracker = window._run_tracker_obj = RS.RunTracker(since=0, quiet=0)
    assert tracker.observe(1, [state]) is None
    state.status, state.ok = S.DONE, 4
    window._forget({state.id})
    summary = tracker.observe(2, [])
    assert summary.total == 1 and summary.counts["ok"] == 1 and summary.new_files == 4


@pytest.mark.parametrize("dominant", ["paused", "held"])
def test_retry_softblock_observes_real_cooldown_while_platform_paused(make_window, monkeypatch, dominant):
    window = make_window()
    state = _task(window, 1, S.FAILED, 0, platform="instagram")
    state.error_reason = "soft_block"
    window.sched.cooldown_until["instagram"] = time.time() + 300
    monkeypatch.setattr(window, "_platform_states", lambda **kwargs: {"instagram": (dominant, None)})
    assert window._retry_skip_of()(state) == "soft_block"


def test_waiting_reason_elides_without_growing_window_or_losing_full_tooltip():
    window = QMainWindow()
    notices = NoticeBar()
    strip = StatusStrip(SimpleNamespace(_resume_platform=lambda key: None), window.statusBar(), notices)
    window.resize(800, 300)
    window.show()
    QApplication.processEvents()
    full = "Instagram 冷却中；" + "很长的等待原因和平台名称" * 16
    strip.set_reason(full, platform="instagram")
    QApplication.processEvents()
    shot(window, "04-long-waiting-reason.png")
    try:
        assert window.width() == 800, (window.width(), window.minimumSizeHint().width())
        assert strip.reason_label.toolTip() == full
        assert strip.reason_label.accessibleName() == full
        assert QLabel.text(strip.reason_label).endswith("…")
    finally:
        window.close()
        window.deleteLater()
        notices.deleteLater()


@pytest.mark.parametrize("mode,keep_choice,expected_release", [
    ("auto", True, True), ("file", True, False), ("browser", True, False),
    ("file", False, True), ("browser", False, False), ("none", True, True),
])
def test_logout_keeps_verification_if_effective_login_remains(fresh_appdata, og_tmp, monkeypatch,
                                                            mode, keep_choice, expected_release):
    own = og_tmp / "synthetic-cookie.txt"
    own.write_text("synthetic fixture only", encoding="utf-8")
    export = login_cookie_file("instagram")
    export.write_text("synthetic export only", encoding="utf-8")
    settings = Settings()
    settings.cookies["instagram"] = {"mode": mode, "file": str(own), "browser": "firefox"}
    released = []
    monkeypatch.setattr(LD.login_guard, "release", released.append)
    monkeypatch.setattr(LD, "_clear_profile", lambda platform: None)
    LD.logout("instagram", settings, keep_choice=keep_choice)
    assert released == (["instagram"] if expected_release else [])
    assert own.exists() and not export.exists()


def test_logout_failed_export_removal_does_not_release(fresh_appdata, monkeypatch):
    export = login_cookie_file("instagram")
    export.write_text("synthetic export", encoding="utf-8")
    original = Path.unlink
    def unlink(path, *args, **kwargs):
        if path == export:
            raise PermissionError("fixture locked export")
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, "unlink", unlink)
    monkeypatch.setattr(LD, "_clear_profile", lambda platform: None)
    monkeypatch.setattr(LD.login_guard, "release", lambda platform: pytest.fail("effective export remains"))
    LD.logout("instagram", Settings())
    assert export.exists()


def test_archive_serialization_failure_has_no_partial_batch(fresh_appdata):
    path = TA.archive_file()
    path.write_text('{"old":true}\n', encoding="utf-8")
    before = path.read_bytes()
    assert TA.append_archive([{"spec": {"id": "ok"}}, {"bad": object()}]) == 0
    assert path.read_bytes() == before


def test_archive_disk_error_rolls_back_partial_bytes(fresh_appdata, monkeypatch):
    path = TA.archive_file()
    path.write_text('{"old":true}\n', encoding="utf-8")
    before = path.read_bytes()
    original = Path.open
    class PartialWriter:
        def __init__(self, stream):
            self.stream = stream
        def __getattr__(self, key):
            return getattr(self.stream, key)
        def __enter__(self):
            return self
        def __exit__(self, *args):
            self.stream.close()
        def write(self, payload):
            self.stream.write(payload[:9])
            self.stream.flush()
            raise OSError("fixture disk full")
    def open_file(target, *args, **kwargs):
        stream = original(target, *args, **kwargs)
        return PartialWriter(stream) if target == path and args == ("a+b",) else stream
    monkeypatch.setattr(Path, "open", open_file)
    assert TA.append_archive([{"spec": {"id": "a"}}, {"spec": {"id": "b"}}]) == 0
    assert path.read_bytes() == before


def test_failed_cookie_choice_save_keeps_effective_file_hold(fresh_appdata, og_tmp, monkeypatch):
    cookie = og_tmp / "fake.txt"
    cookie.write_text("fixture", encoding="utf-8")
    settings = Settings()
    settings.cookies["instagram"] = {"mode": "file", "file": str(cookie)}
    monkeypatch.setattr(settings, "save", lambda: (_ for _ in ()).throw(PermissionError("fixture")))
    monkeypatch.setattr(LD, "_clear_profile", lambda platform: None)
    monkeypatch.setattr(LD.login_guard, "release", lambda platform: pytest.fail("source was not removed"))
    LD.logout("instagram", settings)
    assert settings.cookie_spec("instagram") == {"file": str(cookie)}


@pytest.mark.parametrize("encoding", ["utf-16", "gb18030"])
def test_subscription_import_preserves_names(og_tmp, encoding):
    store = SubscriptionStore(og_tmp / "subs.json")
    dialog = SubscriptionsDialog(store, lambda rows: (0, 0))
    text = "https://www.instagram.com/alice/  # 中文名称\n"
    path = og_tmp / "encoded.txt"
    path.write_bytes(text.encode(encoding))
    try:
        assert dialog.import_from(path) == (1, 0, 0)
        assert store.items[0].name == "中文名称"
    finally:
        dialog.close()
        dialog.deleteLater()


def test_subscription_close_after_store_becomes_readonly_drops_pending_mutation(og_tmp):
    store = SubscriptionStore(og_tmp / "subs.json")
    calls = []
    dialog = SubscriptionsDialog(store, lambda rows: (0, 0), on_pending=calls.append)
    dialog._workers[1] = SimpleNamespace(done=SimpleNamespace(disconnect=lambda: None), cancel=lambda: None)
    dialog._jobs[1] = [("https://t.co/synthetic", "fixture")]
    store.read_only = True
    try:
        dialog._stop_workers()
        assert calls == []
    finally:
        dialog.close()
        dialog.deleteLater()


def test_subscription_background_exception_releases_job_and_keeps_input(og_tmp, monkeypatch):
    store = SubscriptionStore(og_tmp / "subs.json")
    dialog = SubscriptionsDialog(store, lambda rows: (0, 0))
    short = "https://v.douyin.com/synthetic/"
    dialog.add_box.setPlainText(short)
    monkeypatch.setattr(SUB_UI, "resolve_link", lambda *args: (_ for _ in ()).throw(ValueError("fixture matcher")))
    try:
        dialog._resolve_async([(short, "样例")])
        deadline = time.monotonic() + 1
        while dialog.resolving and time.monotonic() < deadline:
            QTest.qWait(20)
        assert dialog.resolving == 0 and dialog._jobs == {}
        assert short in dialog.add_box.toPlainText() and not store.items
        assert "fixture matcher" in dialog.status.text()
    finally:
        dialog.close()
        dialog.deleteLater()


def test_subscription_failed_save_keeps_input_and_reports_unsaved(og_tmp, monkeypatch):
    store = SubscriptionStore(og_tmp / "subs.json")
    original_write = store._write
    monkeypatch.setattr(store, "_write", lambda *args: (_ for _ in ()).throw(PermissionError("fixture")))
    dialog = SubscriptionsDialog(store, lambda rows: (0, 0))
    url = "https://www.instagram.com/alice/"
    dialog.add_box.setPlainText(url)
    try:
        dialog._add_from_box()
        assert "未保存" in dialog.status.text()
        assert url in dialog.add_box.toPlainText()
        monkeypatch.setattr(store, "_write", original_write)
        dialog._add_from_box()
        assert not store.save_failed and store.path.exists()
        assert dialog.add_box.toPlainText() == ""
    finally:
        dialog.close()
        dialog.deleteLater()


@pytest.mark.parametrize("fail", [False, True])
def test_user_settings_confirmation_survives_two_restarts_and_failure(fresh_appdata, og_tmp, monkeypatch, fail):
    (app_dir() / "settings.json").write_bytes(b"invalid fixture")
    first = Settings.load()
    first.out_dir = str(og_tmp / "downloads")
    first.save()
    second = Settings.load()
    second.save()
    third = Settings.load()
    assert third.defaults_only()
    warnings = []
    monkeypatch.setattr(SD.QMessageBox, "warning", lambda *args: warnings.append(args))
    monkeypatch.setattr(SD.autostart, "set_enabled", lambda value: True)
    if fail:
        monkeypatch.setattr(third, "save", lambda: (_ for _ in ()).throw(PermissionError("fixture")))
    dialog = SD.SettingsDialog(third)
    try:
        dialog._save()
        assert third.defaults_only() is fail
        assert Settings.load().defaults_only() is fail
        assert bool(warnings) is fail
        assert dialog.result() == (0 if fail else 1)
    finally:
        dialog.close()
        dialog.deleteLater()


def test_failed_settings_save_undoes_first_login_gate(fresh_appdata, og_tmp, monkeypatch):
    settings = Settings()
    settings.out_dir = str(og_tmp / "downloads")
    cookie = og_tmp / "fake.txt"
    cookie.write_text("synthetic", encoding="utf-8")
    gates = []
    def before(*args):
        gates.append("held")
        return lambda: gates.pop()
    monkeypatch.setattr(SD, "before_first_login", before)
    monkeypatch.setattr(SD.QMessageBox, "warning", lambda *args: None)
    monkeypatch.setattr(settings, "save", lambda: (_ for _ in ()).throw(PermissionError("fixture")))
    dialog = SD.SettingsDialog(settings)
    try:
        mode, _browser, path = dialog._ckw["xiaohongshu"]
        mode.setCurrentIndex(mode.findData("file"))
        path.setText(str(cookie))
        dialog._save()
        assert gates == []
        assert settings.cookie_spec("xiaohongshu") is None
        assert dialog.result() == 0
    finally:
        dialog.close()
        dialog.deleteLater()


def test_overflow_menu_keyboard_selection_and_readonly_subscription_capture(og_tmp, monkeypatch):
    model = FacetModel()
    model.set_facets([Facet(p, label, 123456, platform=p, badge="需验证" if p == "instagram" else "")
                      for p, label in [("instagram", "Instagram"), ("youtube", "YouTube"),
                                       ("pinterest", "Pinterest"), ("twitch", "Twitch"), ("tumblr", "Tumblr")]])
    bar = FM.FacetBar("平台", model, multi=True, max_rows=1)
    bar.resize(220, 30)
    bar.show()
    QApplication.processEvents()
    chosen = []
    class CaptureMenu(FM.FacetMenu):
        def exec(self, point):
            self.popup(point)
            QApplication.processEvents()
            shot(self, "05-facet-overflow-keyboard.png")
            first = next(a for a in self.actions() if a.isEnabled())
            self.setActiveAction(first)
            chosen.append(first.data())
            QTest.keyClick(self, Qt.Key_Return)
    monkeypatch.setattr(FM, "QMenu", CaptureMenu)
    try:
        assert bar.hidden_keys
        bar._open_menu()
        assert model.selection() == set(chosen)
    finally:
        bar.close()
        bar.deleteLater()
    store = SubscriptionStore(og_tmp / "subs.json")
    store.add("https://www.instagram.com/alice/", "只读样例")
    store.read_only = True
    dialog = SubscriptionsDialog(store, lambda selected: pytest.fail("readonly update"))
    dialog.resize(1240, 560)
    dialog.show()
    QApplication.processEvents()
    try:
        shot(dialog, "06-readonly-subscriptions.png")
        assert dialog.add_box.isReadOnly()
        assert not dialog.btn_add.isEnabled()
    finally:
        dialog.close()
        dialog.deleteLater()


def test_zero_unread_notices_uses_muted_actual_palette():
    previous = theme.current()
    window = QMainWindow()
    notices = NoticeBar()
    try:
        for variant in ("light", "dark"):
            theme.apply(variant)
            strip = StatusStrip(SimpleNamespace(), window.statusBar(), notices)
            window.show()
            QApplication.processEvents()
            assert strip.notice_btn.palette().color(QPalette.ButtonText) == theme.token("muted")
    finally:
        window.close()
        window.deleteLater()
        notices.deleteLater()
        theme.apply(previous)


@pytest.mark.parametrize("available", [480, 600])
def test_settings_default_frame_fits_short_available_screen(fresh_appdata, monkeypatch, available):
    monkeypatch.setattr(SD, "available_height", lambda widget: available)
    dialog = SD.SettingsDialog(Settings())
    dialog.show()
    QApplication.processEvents()
    try:
        assert dialog.frameGeometry().height() <= available, (dialog.minimumSize(), dialog.minimumSizeHint(),
            [(dialog.tabs.tabText(i), dialog.tabs.widget(i).minimumSize(), dialog.tabs.widget(i).minimumSizeHint())
             for i in range(dialog.tabs.count())])
        button = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.Ok)
        assert dialog.rect().contains(button.mapTo(dialog, button.rect().center()))
        shot(dialog, f"07-settings-short-{available}.png")
    finally:
        dialog.close()
        dialog.deleteLater()
