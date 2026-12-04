"""Persisted media/motion preferences and their actual Settings dialog transaction."""
from __future__ import annotations

from dataclasses import asdict
import json
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QGroupBox

from cozone.core.settings import Settings, app_dir
from cozone.gui import settings_dialog as SD
from tests import qt_helpers
from tests.tools import v027_settings_rules as V027


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture
def dialogs(monkeypatch, fresh_appdata, og_tmp):
    owned = []
    monkeypatch.setattr(SD, "yt_solver_text", lambda: ("Owned solver metadata", True))
    monkeypatch.setattr(SD.autostart, "set_enabled", lambda enabled: pytest.fail("must not change registry"))

    def make(settings=None, tab="general"):
        settings = settings or Settings()
        settings.out_dir = str(og_tmp / "owned-media")
        settings.check_updates = settings.auto_update_kernel = False
        settings.health_probe_scope = "off"
        dialog = SD.SettingsDialog(settings, tab=tab)
        owned.append(dialog)
        return dialog

    yield make
    for dialog in owned:
        dialog.reject()
        dialog.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def write_settings(document):
    path = app_dir() / "settings.json"
    raw = (json.dumps(document, ensure_ascii=False) + "\r\n").encode("utf-8")
    path.write_bytes(raw)
    return path, raw


def test_legacy_settings_add_defaults_without_rewriting_the_original(fresh_appdata):
    path, raw = write_settings({"images": False, "videos": False, "max_tasks": 3, "onboarding_state": "done"})
    before = path.stat().st_mtime_ns
    loaded = Settings.load()
    assert (loaded.audios, loaded.documents, loaded.motion_mode, loaded.animation_fps) == (True, True, "system", 0)
    assert loaded.notified_v027 is False
    assert not loaded.images and not loaded.videos and loaded.max_tasks == 3
    assert loaded.load_errors == [] and path.read_bytes() == raw and path.stat().st_mtime_ns == before
    assert not (path.parent / "settings.json.bak").exists()


@pytest.mark.parametrize("mode,fps", [("system", 0), ("full", 60), ("reduced", 0)])
def test_new_preferences_roundtrip_with_the_legacy_selection(mode, fps, fresh_appdata):
    settings = Settings(images=False, videos=True, audios=False, documents=False,
                        motion_mode=mode, animation_fps=fps)
    settings.save()
    loaded = Settings.load()
    assert (loaded.audios, loaded.documents, loaded.motion_mode, loaded.animation_fps) == (False, False, mode, fps)
    assert loaded.images is False and loaded.videos is True and loaded.load_errors == []


@pytest.mark.parametrize("field,value,expected", [
    ("motion_mode", "invalid", "system"), ("motion_mode", None, "system"),
    ("animation_fps", True, 0), ("animation_fps", -1, 0), ("animation_fps", 240, 0),
    ("animation_fps", "NaN", 0), ("audios", "invalid", True), ("documents", [], True),
    ("notified_v027", "invalid", False),
])
def test_invalid_new_preferences_are_repaired_in_memory_only(field, value, expected, fresh_appdata):
    path, raw = write_settings({field: value})
    loaded = Settings.load()
    assert getattr(loaded, field) == expected and type(getattr(loaded, field)) is type(expected)
    assert any(error.startswith(field) for error in loaded.load_errors)
    assert path.read_bytes() == raw


def test_new_value_coercion_is_explicit_and_does_not_change_the_file(fresh_appdata):
    path, raw = write_settings({"audios": "no", "documents": 0, "motion_mode": " FULL ", "animation_fps": "60"})
    loaded = Settings.load()
    assert (loaded.audios, loaded.documents, loaded.motion_mode, loaded.animation_fps) == (False, False, "full", 60)
    assert not loaded.load_errors and path.read_bytes() == raw


def test_default_projection_keeps_every_old_field_and_its_order():
    document = asdict(Settings())
    old = V027.legacy_document(document)
    assert tuple(document)[-len(V027.OPTION_FIELDS):] == V027.OPTION_FIELDS
    assert V027.legacy_fields(tuple(Settings.__dataclass_fields__)) == tuple(old)
    assert old["images"] is True and old["videos"] is True and old["bt_notice_ack"] == 0
    assert old["yt_codec"] == "compat" and old["yt_pace"] == "safe"
    assert {key: document[key] for key in V027.OPTION_FIELDS} == V027.OPTION_DEFAULTS
    assert V027.legacy_document(dict(document, unknown={"keep": 1}))["unknown"] == {"keep": 1}


@pytest.mark.parametrize("field,value", [("audios", 1), ("documents", False), ("motion_mode", "full"),
                                        ("animation_fps", False), ("animation_fps", 60), ("notified_v027", True)])
def test_historical_projection_cannot_hide_any_nondefault_change(field, value):
    document = dict(V027.OPTION_DEFAULTS, images=False, unknown="keep")
    document[field] = value
    with pytest.raises(AssertionError):
        V027.legacy_document(document)


def test_notice_acknowledgement_roundtrips_without_changing_media_defaults(fresh_appdata):
    settings = Settings()
    assert settings.notified_v027 is False
    settings.notified_v027 = True
    settings.save()
    loaded = Settings.load()
    assert loaded.notified_v027 is True and loaded.audios and loaded.documents
    assert loaded.motion_mode == "system" and loaded.animation_fps == 0 and loaded.load_errors == []


def test_cancel_does_not_mutate_settings_or_emit_live_preferences(dialogs):
    settings = Settings()
    dialog = dialogs(settings)
    before = asdict(settings)
    signals = []
    dialog.motion_preferences_changed.connect(lambda *value: signals.append(value))
    dialog.audios.setChecked(False)
    dialog.documents.setChecked(False)
    dialog.motion_mode.setCurrentIndex(dialog.motion_mode.findData("reduced"))
    dialog.animation_fps.setCurrentIndex(dialog.animation_fps.findData(60))
    dialog.reject()
    assert asdict(settings) == before and signals == []


def test_successful_dialog_save_persists_before_emitting_live_preferences(dialogs):
    settings = Settings()
    dialog = dialogs(settings)
    observed = []

    def committed(mode, fps):
        saved = Settings.load()
        observed.append((mode, fps, saved.audios, saved.documents, saved.motion_mode, saved.animation_fps))

    dialog.motion_preferences_changed.connect(committed)
    dialog.audios.setChecked(False)
    dialog.documents.setChecked(False)
    dialog.motion_mode.setCurrentIndex(dialog.motion_mode.findData("full"))
    dialog.animation_fps.setCurrentIndex(dialog.animation_fps.findData(60))
    dialog._save()
    assert dialog.result() == QDialog.Accepted
    assert observed == [("full", 60, False, False, "full", 60)]
    assert settings.images and settings.videos and settings.yt_codec == "compat" and settings.yt_pace == "safe"


def test_failed_dialog_save_restores_all_fields_and_emits_nothing(dialogs, monkeypatch):
    settings = Settings()
    dialog = dialogs(settings)
    before = asdict(settings)
    signals, warnings = [], []
    dialog.motion_preferences_changed.connect(lambda *value: signals.append(value))
    monkeypatch.setattr(SD.QMessageBox, "warning", lambda *args: warnings.append(args[2]))

    def fail():
        raise OSError("owned disk full")

    monkeypatch.setattr(settings, "confirm_reset", fail)
    dialog.audios.setChecked(False)
    dialog.motion_mode.setCurrentIndex(dialog.motion_mode.findData("reduced"))
    dialog.animation_fps.setCurrentIndex(dialog.animation_fps.findData(60))
    dialog._save()
    assert dialog.result() != QDialog.Accepted and signals == [] and warnings
    assert asdict(settings) == before


def test_rate_hint_reports_screen_capability_not_measured_fps(dialogs, monkeypatch):
    dialog = dialogs()
    monkeypatch.setattr(dialog, "screen", lambda: SimpleNamespace(refreshRate=lambda: 240.0))
    dialog._update_motion_hint()
    assert "约 240 Hz" in dialog.motion_hint.text()
    assert "非软件实际帧率" in dialog.motion_hint.toolTip()
    assert dialog.animation_fps.currentData() == 0 and dialog.animation_fps.isEnabled()
    dialog.motion_mode.setCurrentIndex(dialog.motion_mode.findData("reduced"))
    assert not dialog.animation_fps.isEnabled() and "省略过渡动画" in dialog.motion_hint.text()
    dialog.motion_mode.setCurrentIndex(dialog.motion_mode.findData("full"))
    assert dialog.animation_fps.isEnabled()


def test_groups_keep_seven_pages_and_bound_numeric_controls(dialogs):
    dialog = dialogs(tab="concurrency")
    assert [dialog.tabs.tabText(i) for i in range(dialog.tabs.count())] == [
        "常规", "并发与速度", "登录 / Cookie", "网络", "画质与大小", "YouTube", "平台"]
    assert "BT 下载" not in [dialog.tabs.tabText(i) for i in range(dialog.tabs.count())]
    groups = {group.title() for group in dialog.findChildren(QGroupBox)}
    assert {"外观与动效", "新任务的默认内容", "速度与并发", "调度与下载时段"} <= groups
    assert all(control.maximumWidth() == 192 for control in
               (dialog.max_tasks, dialog.file_workers, dialog.chunks, dialog.speed_limit, dialog.global_download))
    assert dialog.motion_mode.accessibleName() == "界面动效"
    assert dialog.animation_fps.accessibleName() == "动画帧率上限"


def test_motion_controls_remain_in_the_keyboard_focus_chain(dialogs):
    dialog = dialogs()
    dialog.show()
    dialog.activateWindow()
    dialog.general_scroll.ensureWidgetVisible(dialog.motion_mode)
    dialog.motion_mode.setFocus(Qt.TabFocusReason)
    QCoreApplication.processEvents()
    assert QApplication.focusWidget() is dialog.motion_mode
    QTest.keyClick(dialog.motion_mode, Qt.Key_Tab)
    assert QApplication.focusWidget() is dialog.animation_fps
