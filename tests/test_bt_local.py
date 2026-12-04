"""The loopback seeder waits for native startup rather than exposing an unusable peer to engine tests."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import bt_local as BL
from cozone.engines import bt_session


class NativeStartup:
    def __init__(self, states, alert=None):
        self.states, self.alert = states, alert
        self.step, self.now, self.closed = 0, 0.0, False
        self.ses = self

    def add_torrent(self, params):
        return self

    def listen_port(self):
        return self.states[min(self.step, len(self.states) - 1)][0]

    def status(self):
        return SimpleNamespace(is_seeding=self.states[min(self.step, len(self.states) - 1)][1], state="starting")

    def alerts(self):
        alert, self.alert = self.alert, None
        return [alert] if alert is not None else []

    def wait(self, ms):
        self.now += ms / 1000
        self.step += 1

    def close(self):
        self.closed = True


def fake_native(monkeypatch, states, alert=None):
    native = NativeStartup(states, alert)
    lib = SimpleNamespace(add_torrent_params=lambda: SimpleNamespace(flags=0), bdecode=lambda data: data,
                          torrent_info=lambda data: data,
                          torrent_flags=SimpleNamespace(seed_mode=1, auto_managed=2, paused=4))
    monkeypatch.setattr(BL, "lt", lambda: lib)
    monkeypatch.setattr(bt_session, "open_session", lambda *args, **kwargs: native)
    monkeypatch.setattr(BL.time, "monotonic", lambda: native.now)
    return native


@pytest.mark.parametrize("states", [[(0, False), (45123, False), (45123, True)],
                                    [(0, True), (0, True), (45123, True)]],
                         ids=["torrent-starts-after-listener", "listener-starts-after-torrent"])
def test_seeder_waits_for_both_listener_and_metadata(monkeypatch, og_tmp, states):
    native = fake_native(monkeypatch, states)
    seeder = BL.Seeder(b"fake torrent", og_tmp)
    try:
        assert native.step == 2 and not native.closed
        assert seeder.peer == "127.0.0.1:45123" and seeder.handle.status().is_seeding
    finally:
        seeder.close()
    assert native.closed


@pytest.mark.parametrize("kind", ["listen_failed_alert", "torrent_error_alert", "file_error_alert"])
def test_a_seeder_start_error_is_reported_and_the_session_closed(monkeypatch, og_tmp, kind):
    alert = type(kind, (), {"message": lambda self: "native startup failure"})()
    native = fake_native(monkeypatch, [(0, False)], alert)
    with pytest.raises(AssertionError, match=f"{kind}: native startup failure"):
        BL.Seeder(b"fake torrent", og_tmp)
    assert native.closed and native.step == 0


def test_a_seeder_start_timeout_is_bounded_and_closes_the_session(monkeypatch, og_tmp):
    native = fake_native(monkeypatch, [(0, False)])
    with pytest.raises(AssertionError, match="not ready: port=0, is_seeding=False"):
        BL.Seeder(b"fake torrent", og_tmp)
    assert native.closed and 10 <= native.now < 10.1
