"""Regression tests for automatic OS default audio output routing (headphone hot-plug)."""
from __future__ import annotations

import gc
import logging
import os
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QByteArray, QCoreApplication, QEvent, QObject, Qt, Signal
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication
import pytest

from cozone.gui import audio_routing


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


class _FakeDevice:
    def __init__(self, dev_id: bytes | str, description: str = "", *, null: bool = False) -> None:
        self._id = QByteArray(dev_id.encode("utf-8") if isinstance(dev_id, str) else dev_id)
        self._description = description
        self._null = null

    def id(self) -> QByteArray:
        return self._id

    def description(self) -> str:
        return self._description

    def isNull(self) -> bool:  # noqa: N802
        return self._null


class _FakeAudioOutput(QObject):
    def __init__(
        self,
        device: _FakeDevice,
        *,
        volume: float = 0.75,
        muted: bool = False,
        reset_on_switch: bool = False,
        on_switch=None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._device = device
        self._volume = float(volume)
        self._muted = bool(muted)
        self._reset_on_switch = reset_on_switch
        self._on_switch = on_switch
        self.set_device_calls: list[_FakeDevice] = []
        self.set_volume_calls: list[float] = []
        self.set_muted_calls: list[bool] = []

    def device(self) -> _FakeDevice:
        return self._device

    def setDevice(self, dev: _FakeDevice) -> None:  # noqa: N802
        self._device = dev
        self.set_device_calls.append(dev)
        if self._reset_on_switch:
            self._volume = 1.0
            self._muted = False
        if callable(self._on_switch):
            self._on_switch(dev)

    def volume(self) -> float:
        return self._volume

    def setVolume(self, vol: float) -> None:  # noqa: N802
        self._volume = float(vol)
        self.set_volume_calls.append(self._volume)

    def isMuted(self) -> bool:  # noqa: N802
        return self._muted

    def setMuted(self, muted: bool) -> None:  # noqa: N802
        self._muted = bool(muted)
        self.set_muted_calls.append(self._muted)


class _StubAudioNoDevice:
    """Minimal stub like _FakeMusicAudioOutput lacking device()/setDevice()."""

    def __init__(self) -> None:
        self.vol = 0.5
        self.muted = False

    def volume(self) -> float:
        return self.vol

    def setVolume(self, vol: float) -> None:  # noqa: N802
        self.vol = float(vol)

    def isMuted(self) -> bool:  # noqa: N802
        return self.muted

    def setMuted(self, muted: bool) -> None:  # noqa: N802
        self.muted = bool(muted)


class _FakePlaybackState:
    StoppedState = 0
    PlayingState = 1
    PausedState = 2


class _FakeMediaPlayer(QObject):
    PlaybackState = _FakePlaybackState
    playbackStateChanged = Signal(object)


def _make_fake_media_devices_cls(initial_default: _FakeDevice):
    instances: list[QObject] = []
    state = {"default": initial_default}

    class _FakeMediaDevices(QObject):
        audioOutputsChanged = Signal()

        def __init__(self, parent: QObject | None = None) -> None:
            super().__init__(parent)
            instances.append(self)

        @staticmethod
        def defaultAudioOutput() -> _FakeDevice:  # noqa: N802
            return state["default"]

    return _FakeMediaDevices, state, instances


@pytest.fixture(autouse=True)
def _clean_audio_router():
    audio_routing.shutdown_audio_output_router()
    yield
    audio_routing.shutdown_audio_output_router()
    app = QCoreApplication.instance()
    if app is not None:
        app.processEvents()


def test_sync_noop_when_already_on_default():
    speaker = _FakeDevice(b"{speaker-1}", "Speakers (Realtek)")
    ao = _FakeAudioOutput(speaker)
    assert audio_routing.sync_audio_output_to_default(ao, default_device=speaker) is False
    assert ao.set_device_calls == []


def test_sync_switches_and_preserves_volume_and_mute_even_if_backend_resets(caplog):
    speaker = _FakeDevice(b"{speaker-1}", "Speakers (Realtek)")
    headset = _FakeDevice(b"{usb-headset-2}", "Alice's Private Headphones")
    ao = _FakeAudioOutput(speaker, volume=0.35, muted=True, reset_on_switch=True)

    with caplog.at_level(logging.DEBUG, logger=audio_routing.__name__):
        changed = audio_routing.sync_audio_output_to_default(ao, default_device=headset)

    assert changed is True
    assert bytes(ao.device().id()) == b"{usb-headset-2}"
    assert ao.volume() == pytest.approx(0.35)
    assert ao.isMuted() is True
    assert ao.set_volume_calls == [pytest.approx(0.35)]
    assert ao.set_muted_calls == [True]
    # Privacy: personal headset label must never appear in debug logs.
    assert "Alice" not in caplog.text
    assert "Headphones" not in caplog.text


def test_sync_skips_null_default_and_handles_same_id_renamed_device():
    speaker = _FakeDevice(b"{endpoint-1}", "Speakers")
    null_dev = _FakeDevice(b"", "", null=True)
    renamed = _FakeDevice(b"{endpoint-1}", "Headphones")
    ao = _FakeAudioOutput(speaker)

    assert audio_routing.sync_audio_output_to_default(ao, default_device=null_dev) is False
    assert bytes(ao.device().id()) == b"{endpoint-1}"
    assert ao.set_device_calls == []

    assert audio_routing.sync_audio_output_to_default(ao, default_device=renamed) is True
    assert ao.device().description() == "Headphones"


def test_stub_audio_output_without_device_api_is_safe_noop(monkeypatch):
    def _must_not_load():
        raise AssertionError("QMediaDevices should not be imported for device-less stubs")

    monkeypatch.setattr(audio_routing, "_load_media_devices_class", _must_not_load)
    stub = _StubAudioNoDevice()
    assert audio_routing.follow_default_audio_output(stub) is False
    assert audio_routing.sync_audio_output_to_default(stub) is False
    audio_routing.unfollow_default_audio_output(stub)


def test_hotplug_switches_all_live_players_and_back_on_unplug(qapp, monkeypatch):
    speaker = _FakeDevice(b"{speaker-1}", "Realtek Speaker")
    wired = _FakeDevice(b"{wired-2}", "USB-C Wired Headset")
    fake_cls, state, instances = _make_fake_media_devices_cls(speaker)
    monkeypatch.setattr(audio_routing, "_load_media_devices_class", lambda: fake_cls)

    cinema_ao = _FakeAudioOutput(speaker, volume=0.8, muted=False)
    music_ao = _FakeAudioOutput(speaker, volume=0.4, muted=False)
    hover_ao = _FakeAudioOutput(speaker, volume=0.0, muted=True)

    assert audio_routing.follow_default_audio_output(cinema_ao) is True
    assert audio_routing.follow_default_audio_output(music_ao) is True
    assert audio_routing.follow_default_audio_output(hover_ao) is True
    # Duplicate registration stays idempotent.
    assert audio_routing.follow_default_audio_output(cinema_ao) is True
    assert len(instances) == 1
    assert audio_routing._router is not None
    assert audio_routing._router.active_count == 3

    # Plug in wired headphones mid-session.
    state["default"] = wired
    instances[0].audioOutputsChanged.emit()
    qapp.processEvents()

    for ao in (cinema_ao, music_ao, hover_ao):
        assert bytes(ao.device().id()) == b"{wired-2}"
        assert len(ao.set_device_calls) == 1
    assert hover_ao.isMuted() is True
    assert hover_ao.volume() == pytest.approx(0.0)

    # Unplug wired headphones -> back to laptop speaker.
    state["default"] = speaker
    instances[0].audioOutputsChanged.emit()
    qapp.processEvents()

    for ao in (cinema_ao, music_ao, hover_ao):
        assert bytes(ao.device().id()) == b"{speaker-1}"
        assert len(ao.set_device_calls) == 2


def test_delayed_default_flip_caught_by_coalesced_settle_timer(qapp, monkeypatch):
    speaker = _FakeDevice(b"{speaker-1}", "Speaker")
    wired = _FakeDevice(b"{wired-2}", "Wired Headset")
    fake_cls, state, instances = _make_fake_media_devices_cls(speaker)
    monkeypatch.setattr(audio_routing, "_SETTLE_DELAY_MS", 30)
    monkeypatch.setattr(audio_routing, "_load_media_devices_class", lambda: fake_cls)

    ao = _FakeAudioOutput(speaker)
    assert audio_routing.follow_default_audio_output(ao) is True

    # Initial OS plug-in event arrives before Windows flips the default endpoint.
    instances[0].audioOutputsChanged.emit()
    qapp.processEvents()
    assert bytes(ao.device().id()) == b"{speaker-1}"

    # Default endpoint settles shortly afterwards without another signal.
    state["default"] = wired
    QTest.qWait(90)
    qapp.processEvents()
    assert bytes(ao.device().id()) == b"{wired-2}"
    assert len(ao.set_device_calls) == 1


def test_playback_start_and_app_activation_resync_missed_change(qapp, monkeypatch):
    speaker = _FakeDevice(b"{speaker-1}", "Speaker")
    wired = _FakeDevice(b"{wired-2}", "Wired Headset")
    bt = _FakeDevice(b"{bt-3}", "Bluetooth Headset")
    fake_cls, state, _instances = _make_fake_media_devices_cls(speaker)
    monkeypatch.setattr(audio_routing, "_load_media_devices_class", lambda: fake_cls)

    player = _FakeMediaPlayer()
    ao = _FakeAudioOutput(speaker)
    assert audio_routing.follow_default_audio_output(ao, player=player) is True

    # Default changes without audioOutputsChanged firing; pause/stop do not switch.
    state["default"] = wired
    player.playbackStateChanged.emit(_FakePlaybackState.PausedState)
    player.playbackStateChanged.emit(_FakePlaybackState.StoppedState)
    assert bytes(ao.device().id()) == b"{speaker-1}"

    # Entering PlayingState immediately syncs to the new default.
    player.playbackStateChanged.emit(_FakePlaybackState.PlayingState)
    assert bytes(ao.device().id()) == b"{wired-2}"

    # Returning focus to the app syncs another missed change.
    state["default"] = bt
    router = audio_routing._router
    assert router is not None
    router._on_app_state_changed(Qt.ApplicationState.ApplicationInactive)
    assert bytes(ao.device().id()) == b"{wired-2}"
    router._on_app_state_changed(Qt.ApplicationState.ApplicationActive)
    assert bytes(ao.device().id()) == b"{bt-3}"


def test_reentrant_set_device_and_lifecycle_cleanup(qapp, monkeypatch):
    speaker = _FakeDevice(b"{speaker-1}", "Speaker")
    wired = _FakeDevice(b"{wired-2}", "Wired Headset")
    fake_cls, state, instances = _make_fake_media_devices_cls(speaker)
    monkeypatch.setattr(audio_routing, "_load_media_devices_class", lambda: fake_cls)

    reentered = []
    ao_re = _FakeAudioOutput(
        speaker,
        on_switch=lambda _dev: reentered.append(audio_routing.sync_all_audio_outputs()),
    )
    ao_temp = _FakeAudioOutput(speaker)
    ao_gc = _FakeAudioOutput(speaker)
    ao_manual = _FakeAudioOutput(speaker)
    assert audio_routing.follow_default_audio_output(ao_re) is True
    assert audio_routing.follow_default_audio_output(ao_temp) is True
    assert audio_routing.follow_default_audio_output(ao_gc) is True
    assert audio_routing.follow_default_audio_output(ao_manual) is True

    # Explicit untrack removes ao_manual immediately.
    audio_routing.unfollow_default_audio_output(ao_manual)
    # Deleting Qt object via deleteLater() or dropping the last reference auto-untracks.
    ao_temp.deleteLater()
    del ao_temp
    del ao_gc
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qapp.processEvents()
    gc.collect()

    assert audio_routing._router is not None
    assert audio_routing._router.active_count == 1

    state["default"] = wired
    instances[0].audioOutputsChanged.emit()
    qapp.processEvents()
    assert bytes(ao_re.device().id()) == b"{wired-2}"
    assert bytes(ao_manual.device().id()) == b"{speaker-1}"
    assert reentered == [0]

    # Shutdown clears router cleanly and ignores later events.
    audio_routing.shutdown_audio_output_router()
    assert audio_routing._router is None
    state["default"] = speaker
    instances[0].audioOutputsChanged.emit()
    qapp.processEvents()
    assert bytes(ao_re.device().id()) == b"{wired-2}"


def test_real_qt_multimedia_qaudiooutput_registration(qapp):
    from cozone.gui.music_player import multimedia

    mm = multimedia()
    if mm is None:
        pytest.skip("QtMultimedia unavailable in this environment")
    QMediaPlayer, QAudioOutput = mm
    mp = QMediaPlayer()
    ao = QAudioOutput()
    try:
        mp.setAudioOutput(ao)
        assert audio_routing.follow_default_audio_output(ao, player=mp) is True
        assert audio_routing._router is not None
        assert audio_routing._router.active_count == 1
        assert audio_routing.sync_all_audio_outputs() == 0
    finally:
        audio_routing.unfollow_default_audio_output(ao)
        mp.setAudioOutput(None)
        ao.deleteLater()
        mp.deleteLater()
        qapp.processEvents()


def test_viewer_player_follows_and_unfollows_default_audio_output(qapp, monkeypatch):
    from cozone.gui.viewer_player import _Player

    speaker = _FakeDevice(b"{speaker-1}", "Speaker")
    wired = _FakeDevice(b"{wired-2}", "Wired Headset")
    fake_cls, state, instances = _make_fake_media_devices_cls(speaker)
    monkeypatch.setattr(audio_routing, "_load_media_devices_class", lambda: fake_cls)

    class _FakeSink(QObject):
        videoFrameChanged = Signal(object)

    class _FakeVideo(QObject):
        def __init__(self) -> None:
            super().__init__()
            self._sink = _FakeSink(self)

        def setFocusPolicy(self, *_args) -> None:  # noqa: N802
            pass

        def setAccessibleName(self, *_args) -> None:  # noqa: N802
            pass

        def videoSink(self) -> _FakeSink:  # noqa: N802
            return self._sink

    class _FakeViewerMP(_FakeMediaPlayer):
        class Loops:
            Once = 1
            Infinite = -1

        errorOccurred = Signal(object, str)
        positionChanged = Signal(int)
        durationChanged = Signal(int)
        mediaStatusChanged = Signal(object)

        def setAudioOutput(self, _ao) -> None:  # noqa: N802
            pass

        def setVideoOutput(self, _vo) -> None:  # noqa: N802
            pass

        def setSource(self, _url) -> None:  # noqa: N802
            pass

    def _make_ao(parent=None):
        return _FakeAudioOutput(speaker, parent=parent)

    vp = _Player((_FakeViewerMP, _make_ao, _FakeVideo))
    assert audio_routing._router is not None
    assert audio_routing._router.active_count == 1

    state["default"] = wired
    instances[0].audioOutputsChanged.emit()
    qapp.processEvents()
    assert bytes(vp.audio.device().id()) == b"{wired-2}"

    vp.dispose()
    qapp.processEvents()
    assert audio_routing._router.active_count == 0


def test_every_player_audio_output_site_is_wired():
    root = Path(__file__).resolve().parents[1] / "cozone"
    # v1.4.0 D11: gui/studio/vhub_widgets.py uses pooled muted hover preview with ZERO QAudioOutput (setAudioOutput(None)).
    # v1.5.0 E13: gui/studio/javdb_player_host.py wires follow_default_audio_output(ao, player=mp).
    expected_sites = {
        "gui/music_player.py",
        "gui/viewer_player.py",
        "gui/studio/cinema_player.py",
        "gui/studio/javdb_player_host.py",
        "gui/studio/library_lightbox.py",
    }
    found_set_audio = set()
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        text = path.read_text(encoding="utf-8")
        if ".setAudioOutput(" in text:
            # Ignore explicit detachment calls (.setAudioOutput(None)) where no QAudioOutput is attached.
            non_none_attach = any(
                ".setAudioOutput(" in line and ".setAudioOutput(None)" not in line
                for line in text.splitlines()
            )
            if not non_none_attach:
                continue
            found_set_audio.add(rel)
            assert "follow_default_audio_output(" in text, (
                f"{rel} attaches a QAudioOutput without calling follow_default_audio_output()"
            )
    assert found_set_audio == expected_sites
