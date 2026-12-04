"""Shared, read-only motion preferences for decorative UI transitions.

The policy does not schedule frames or persist settings. Native reduced-motion
preferences use Qt's public accessibility hints where available; force switches
continue to take precedence over a user's full-animation preference.
"""
from __future__ import annotations

from collections.abc import Mapping
import os

from PySide6.QtCore import QEvent, QObject, Qt, Signal
from PySide6.QtGui import QGuiApplication

_AUTOMATIC = object()
_FORCE_PROPERTY = "cozone.reduceMotion"
_TRUE = frozenset(("1", "true", "yes", "on"))
_MODES = frozenset(("system", "full", "reduced"))
def _reduce_motion_env() -> str:
    # v0.91 (rename): the current name first; a user who still exports the legacy one
    # keeps its effect (see cozone.core.legacy_names).
    from ..core.legacy_names import LEGACY_REDUCE_MOTION_ENV, REDUCE_MOTION_ENV

    value = os.environ.get(REDUCE_MOTION_ENV)
    if value is None:
        value = os.environ.get(LEGACY_REDUCE_MOTION_ENV, "")
    return value


def _mode(value: object) -> str:
    normalized = value.strip().lower() if isinstance(value, str) else ""
    return normalized if normalized in _MODES else "system"


def _fps(value: object) -> int:
    if type(value) is int and value in (0, 60):
        return value
    if isinstance(value, str) and value.strip() in ("0", "60"):
        return int(value.strip())
    return 0


def _requested(value: object) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in _TRUE
    return value is True or (type(value) is int and value == 1)


def _setting(settings: object, name: str, default: object) -> object:
    if isinstance(settings, Mapping):
        return settings.get(name, default)
    return getattr(settings, name, default)


class MotionPolicy(QObject):
    """Effective motion preferences; ``settings`` is read only at construction.

    ``app`` and ``preference_source`` are optional injection points. Passing
    ``None`` explicitly disables that source. ``refresh`` rereads dynamic force
    switches and the native hint, while ``set_preferences`` updates this policy
    without changing or saving the supplied settings object.
    """

    changed = Signal()

    def __init__(self, settings=None, parent=None, *, app=_AUTOMATIC, preference_source=_AUTOMATIC):
        super().__init__(parent)
        self._closed = False
        self._mode = _mode(_setting(settings, "motion_mode", "system"))
        self._animation_fps = _fps(_setting(settings, "animation_fps", 0))
        self._app = QGuiApplication.instance() if app is _AUTOMATIC else app
        self._style_hints = None
        self._accessibility = None
        self._connections = []
        self._filter_installed = False
        self._reduced = False

        if preference_source is _AUTOMATIC:
            if self._app is not None:
                try:
                    # Keep BOTH wrappers alive: accessibility belongs to the
                    # style-hints object and must not outlive that wrapper.
                    self._style_hints = self._app.styleHints()
                    accessibility = getattr(self._style_hints, "accessibility", None)
                    if callable(accessibility):
                        self._accessibility = accessibility()
                except (AttributeError, RuntimeError, TypeError):
                    pass
            self._preference_source = self._accessibility
        else:
            self._preference_source = preference_source

        source = self._preference_source
        if source is not None:
            signal = getattr(source, "motionPreferenceChanged", None)
            if signal is not None:
                try:
                    signal.connect(self._preference_changed)
                    self._connections.append((signal, self._preference_changed))
                except (AttributeError, RuntimeError, TypeError):
                    pass
        if self._app is not None:
            try:
                self._app.installEventFilter(self)
                self._filter_installed = True
            except (AttributeError, RuntimeError, TypeError):
                pass
        self._reduced = self._effective_reduced()

    @property
    def enabled(self) -> bool:
        return not self._reduced and not self._closed

    @property
    def reduced(self) -> bool:
        return self._reduced

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def animation_fps(self) -> int:
        """Requested limit: 0 means automatic, 60 means an explicit 60 Hz cap."""
        return self._animation_fps

    def _effective_reduced(self) -> bool:
        if _requested(_reduce_motion_env()):
            return True
        if self._app is not None:
            try:
                if _requested(self._app.property(_FORCE_PROPERTY)):
                    return True
            except (AttributeError, RuntimeError, TypeError):
                pass
        if self._mode != "system":
            return self._mode == "reduced"
        if self._preference_source is not None:
            try:
                preference = self._preference_source.motionPreference()
                reduced = getattr(getattr(Qt, "MotionPreference", None), "ReducedMotion", None)
                return reduced is not None and preference == reduced
            except (AttributeError, RuntimeError, TypeError):
                pass
        return False

    def _preference_changed(self, *_args) -> None:
        self.refresh()

    def set_preferences(self, mode, animation_fps=0) -> None:
        if self._closed:
            return
        before = (self._mode, self._animation_fps, self._reduced)
        self._mode, self._animation_fps = _mode(mode), _fps(animation_fps)
        self._reduced = self._effective_reduced()
        if before != (self._mode, self._animation_fps, self._reduced):
            self.changed.emit()

    def refresh(self) -> None:
        if self._closed:
            return
        reduced = self._effective_reduced()
        if reduced != self._reduced:
            self._reduced = reduced
            self.changed.emit()

    def eventFilter(self, obj, event):  # noqa: N802
        if (not self._closed and obj is self._app and event.type() == QEvent.DynamicPropertyChange
                and bytes(event.propertyName()) == _FORCE_PROPERTY.encode("ascii")):
            self.refresh()
        return super().eventFilter(obj, event)

    def close(self) -> None:
        """Detach only this policy's observers; never delete shared Qt hints."""
        if self._closed:
            return
        was_enabled = self.enabled
        self._closed = True
        for signal, callback in self._connections:
            try:
                signal.disconnect(callback)
            except (RuntimeError, TypeError):
                pass
        self._connections.clear()
        if self._filter_installed:
            try:
                self._app.removeEventFilter(self)
            except (AttributeError, RuntimeError, TypeError):
                pass
            self._filter_installed = False
        # Retain the wrapper references through QObject teardown, including when
        # close() is called before the QApplication exits.
        if was_enabled:
            self.changed.emit()
