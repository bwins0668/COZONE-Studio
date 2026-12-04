"""Actual Qt signals and dynamic properties with synthetic preference sources."""
from __future__ import annotations

import gc
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtTest import QSignalSpy
from shiboken6 import isValid

from cozone.gui.motion_policy import MotionPolicy
from tests import qt_helpers


class PreferenceSource(QObject):
    motionPreferenceChanged = Signal(object)

    def __init__(self, reduced=False):
        super().__init__()
        self.value = Qt.MotionPreference.ReducedMotion if reduced else Qt.MotionPreference.NoPreference

    def motionPreference(self):  # noqa: N802
        return self.value

    def set_reduced(self, reduced):
        self.value = Qt.MotionPreference.ReducedMotion if reduced else Qt.MotionPreference.NoPreference
        self.motionPreferenceChanged.emit(self.value)


@pytest.fixture(scope="module")
def app(request):
    return qt_helpers.qapp(request)


@pytest.fixture
def policies(app, monkeypatch):
    monkeypatch.delenv("COZONE_REDUCE_MOTION", raising=False)
    monkeypatch.delenv("OMNIGRAB_REDUCE_MOTION", raising=False)
    previous = app.property("cozone.reduceMotion")
    app.setProperty("cozone.reduceMotion", False)
    owned = []

    def make(settings=None, *, source=None, application=app):
        policy = MotionPolicy(settings, app=application, preference_source=source)
        owned.append(policy)
        return policy

    yield make
    for policy in owned:
        policy.close()
    app.setProperty("cozone.reduceMotion", previous)


@pytest.mark.parametrize("mode,os_reduced,expected", [
    ("system", False, False), ("system", True, True),
    ("full", False, False), ("full", True, False),
    ("reduced", False, True), ("reduced", True, True),
])
def test_modes_use_native_hint_only_in_system(policies, mode, os_reduced, expected):
    policy = policies(SimpleNamespace(motion_mode=mode, animation_fps=0), source=PreferenceSource(os_reduced))
    assert policy.mode == mode and policy.reduced is expected
    assert policy.enabled is not expected and policy.animation_fps == 0


def test_preferences_are_read_only_and_refresh_keeps_unpersisted_choice(policies):
    class Settings:
        motion_mode = "system"
        animation_fps = 0

        def save(self):
            pytest.fail("motion policy must not save settings")

    settings = Settings()
    source = PreferenceSource(True)
    policy = policies(settings, source=source)
    assert policy.reduced
    spy = QSignalSpy(policy.changed)
    policy.set_preferences("full", 60)
    assert policy.mode == "full" and policy.enabled and policy.animation_fps == 60
    policy.refresh()
    assert policy.mode == "full" and policy.enabled and spy.count() == 1
    assert settings.motion_mode == "system" and settings.animation_fps == 0


@pytest.mark.parametrize("value", ["1", "true", " YES ", "on"])
def test_environment_force_overrides_full_mode(policies, monkeypatch, value):
    policy = policies(SimpleNamespace(motion_mode="full", animation_fps=60))
    assert policy.enabled
    monkeypatch.setenv("COZONE_REDUCE_MOTION", value)
    policy.refresh()
    assert policy.reduced and not policy.enabled and policy.mode == "full"


@pytest.mark.parametrize("value", ["1", "true", " YES ", "on"])
def test_legacy_environment_force_name_still_applies(policies, monkeypatch, value):
    # v0.91 (rename): a user who still exports the legacy OMNIGRAB_REDUCE_MOTION keeps its effect
    policy = policies(SimpleNamespace(motion_mode="full", animation_fps=60))
    assert policy.enabled
    monkeypatch.setenv("OMNIGRAB_REDUCE_MOTION", value)
    policy.refresh()
    assert policy.reduced and not policy.enabled and policy.mode == "full"


def test_dynamic_application_property_updates_without_polling(policies, app):
    policy = policies(SimpleNamespace(motion_mode="full", animation_fps=0))
    spy = QSignalSpy(policy.changed)
    app.setProperty("cozone.reduceMotion", True)
    assert policy.reduced and spy.count() == 1
    app.setProperty("an.unrelated.property", True)
    assert spy.count() == 1
    app.setProperty("cozone.reduceMotion", False)
    assert policy.enabled and spy.count() == 2


def test_false_force_values_do_not_disable_full_motion(policies, app, monkeypatch):
    monkeypatch.setenv("COZONE_REDUCE_MOTION", "false")
    app.setProperty("cozone.reduceMotion", "false")
    policy = policies(SimpleNamespace(motion_mode="full", animation_fps=0))
    assert policy.enabled and not policy.reduced


def test_source_signal_refreshes_only_when_effective_value_changes(policies):
    source = PreferenceSource()
    policy = policies(source=source)
    spy = QSignalSpy(policy.changed)
    source.set_reduced(True)
    source.set_reduced(True)
    assert policy.reduced and spy.count() == 1
    policy.set_preferences("full", 0)
    assert policy.enabled and spy.count() == 2
    source.set_reduced(False)
    source.set_reduced(True)
    assert policy.enabled and spy.count() == 2


@pytest.mark.parametrize("mode,fps,expected_mode,expected_fps", [
    (None, None, "system", 0), ("invalid", -1, "system", 0),
    ({}, [], "system", 0), (" FULL ", "60", "full", 60),
    ("reduced", True, "reduced", 0), ("system", 144, "system", 0),
])
def test_invalid_settings_are_normalized_without_native_sources(policies, mode, fps, expected_mode, expected_fps):
    policy = policies(SimpleNamespace(motion_mode=mode, animation_fps=fps), application=None)
    assert policy.mode == expected_mode and policy.animation_fps == expected_fps
    assert policy.reduced is (expected_mode == "reduced")


def test_missing_settings_and_no_application_have_safe_defaults(policies):
    policy = policies(application=None)
    assert policy.mode == "system" and policy.animation_fps == 0
    assert policy.enabled and not policy.reduced
    policy.refresh()


def test_close_is_idempotent_and_disconnects_only_its_own_observers(policies, app):
    source = PreferenceSource()
    unrelated = []
    source.motionPreferenceChanged.connect(unrelated.append)
    policy = policies(source=source)
    spy = QSignalSpy(policy.changed)
    policy.close()
    closed_count = spy.count()
    policy.close()
    source.set_reduced(True)
    app.setProperty("cozone.reduceMotion", True)
    policy.refresh()
    policy.set_preferences("reduced", 60)
    assert len(unrelated) == 1 and spy.count() == closed_count
    assert not policy.enabled and policy.mode == "system" and policy.animation_fps == 0
    assert policy._filter_installed is False and not policy._connections


def test_real_nested_native_hint_wrappers_survive_collection(app, monkeypatch):
    monkeypatch.delenv("COZONE_REDUCE_MOTION", raising=False)
    previous = app.property("cozone.reduceMotion")
    app.setProperty("cozone.reduceMotion", False)
    policy = MotionPolicy(SimpleNamespace(motion_mode="system", animation_fps=0), app=app)
    try:
        assert policy._style_hints is not None and policy._accessibility is not None
        assert policy._preference_source is policy._accessibility
        for _ in range(3):
            gc.collect()
            assert isValid(policy._style_hints) and isValid(policy._accessibility)
            native = policy._accessibility.motionPreference()
            policy.refresh()
            assert policy.reduced is (native == Qt.MotionPreference.ReducedMotion)
        policy.close()
        gc.collect()
        assert isValid(policy._style_hints) and isValid(policy._accessibility)
        assert policy._accessibility.motionPreference() in tuple(Qt.MotionPreference)
    finally:
        policy.close()
        app.setProperty("cozone.reduceMotion", previous)
