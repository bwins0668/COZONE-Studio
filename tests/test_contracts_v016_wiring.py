"""v0.16 contract C16: the main window's wiring of the new scheduler hooks and settings, offscreen in pytest.

* ``check_updates`` reads ``auto_update_kernel`` (检查更新 only checks), ``get_pacing`` gives Instagram's ``ig_pacing``;
* ``on_platform_state`` -> ``Bridge.platform_state`` -> ``_platform_state_changed``: the pauses go to settings.json,
  the cooldowns to scheduler_state.json at once, then ``_on_platform_state`` and ``_facets_refresh``;
* the pauses of the last run hold their platform back from the start; scheduler_state.json is written again right
  after it was read (reading removes it);
* ``_startup_hooks``: ``_safety_startup``, ``_bulk_startup``, then ``_facets_refresh``;
* ``_refresh_spec`` also refreshes the request interval, files per task, chunks and speed limit (settings-3)."""
from __future__ import annotations

import json
import time

import pytest
from PySide6.QtWidgets import QApplication

from cozone.core.models import TaskOptions, TaskSpec
from cozone.core.scheduler import QUEUED
from cozone.core.settings import Settings, scheduler_state_file
from cozone.gui import main_window as mw
from tests import qt_helpers

qt_helpers.silence_message_boxes(mw)


@pytest.fixture(scope="module", autouse=True)
def app(request):
    return qt_helpers.qapp(request)


def _settings(og_tmp) -> Settings:
    s = Settings.load()
    s.out_dir = str(og_tmp / "dl")
    s.restore_tasks = False
    s.check_updates = False
    return s


def _close(w) -> None:
    w._shutdown()
    w.hide()
    w.deleteLater()
    qt_helpers.flush_deferred_deletes()


@pytest.fixture()
def win(app, fresh_appdata, og_tmp):
    w = mw.MainWindow(_settings(og_tmp))
    w._set_paused(True)
    QApplication.processEvents()
    yield w
    _close(w)


@pytest.fixture
def bt_open(monkeypatch):
    """v0.44: the BT refresh contract predates the retirement; opt this test back into the open gate."""
    from cozone.core import bt_policy
    from tests.native_deps import simulate_libtorrent_available

    simulate_libtorrent_available(monkeypatch)
    bt_policy.override_bt_enabled(True)
    yield
    bt_policy.override_bt_enabled(None)


def _spin(cond, timeout=3.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def test_the_engine_update_reads_its_own_switch(win):
    w = win
    w.s.check_updates, w.s.auto_update_kernel = False, True
    assert w.sched.check_updates() is True, "检查更新 only checks; the automatic update has its own key"
    w.s.check_updates, w.s.auto_update_kernel = True, False
    assert w.sched.check_updates() is False


def test_pacing_is_instagrams_setting_only(win):
    w = win
    assert w.sched.pacing_for("instagram") == w.s.ig_pacing_config()
    w.s.ig_pacing = {"mode": "after_block", "rest_s": [40, 80]}
    got = w.sched.pacing_for("instagram")
    assert got["mode"] == "after_block" and got["rest_s"] == [40, 80] and got["session_h"] == 3
    for p in ("x", "douyin", "youtube", "bt"):
        assert w.sched.pacing_for(p) is None, p


def test_a_platform_pause_is_saved_at_once_and_holds_after_a_restart(app, fresh_appdata, og_tmp, monkeypatch):
    seen = []
    monkeypatch.setattr(mw.MainWindow, "_on_platform_state", lambda self, p: seen.append(("state", p)))
    monkeypatch.setattr(mw.MainWindow, "_facets_refresh", lambda self: seen.append(("facets",)))
    w = mw.MainWindow(_settings(og_tmp))
    try:
        QApplication.processEvents()
        seen.clear()
        assert w.sched.pause_platform("douyin") == 0
        assert _spin(lambda: ("state", "douyin") in seen)
        assert seen[-2:] == [("state", "douyin"), ("facets",)], seen
        assert set(Settings.load().paused_platforms) == {"douyin"}
        assert scheduler_state_file().exists(), "the platform state change also writes scheduler_state.json"
    finally:
        _close(w)
    # the next start: the pause holds a new task of that platform back, and it is still saved
    w = mw.MainWindow(_settings(og_tmp))
    try:
        assert set(w.sched.paused_platforms()) == {"douyin"}
        assert w.sched.platform_block("douyin") == "paused"
        st = w.sched.add(TaskSpec(url="https://www.douyin.com/user/MS4wLjABAAAAx", platform="douyin", kind="profile",
                                  out_dir=w.s.out_dir))
        time.sleep(0.3)
        assert st.status == QUEUED and not st.message, "a paused platform's task stays queued, with no text"
        seen.clear()
        w.sched.resume_platform("douyin")
        assert _spin(lambda: ("state", "douyin") in seen)
        assert Settings.load().paused_platforms == {}
    finally:
        _close(w)


def test_a_cooldown_reaches_disk_when_it_starts(win):
    w = win
    f = scheduler_state_file()
    f.unlink(missing_ok=True)
    assert w.sched.cool_down("x", 600, "测试")
    assert _spin(f.exists)
    d = json.loads(f.read_text("utf-8"))
    assert d["cooldown_until"]["x"] > time.time() + 500


def test_scheduler_state_is_written_again_right_after_it_was_read(app, fresh_appdata, og_tmp):
    f = scheduler_state_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    until = time.time() + 1200
    f.write_text(json.dumps({"saved": time.time(), "paused": False, "cooldown_until": {"instagram": until},
                             "throttle": {}, "throttle_raised": {}}), "utf-8")
    w = mw.MainWindow(_settings(og_tmp))
    try:
        assert w.sched.cooldown_until.get("instagram", 0) == pytest.approx(until, abs=1)
        assert f.exists(), "reading removed the file; the cooldown must survive a crash of this run"
        assert json.loads(f.read_text("utf-8"))["cooldown_until"]["instagram"] == pytest.approx(until, abs=1)
    finally:
        _close(w)


def test_without_a_saved_state_nothing_is_written_at_start(app, fresh_appdata, og_tmp):
    f = scheduler_state_file()
    f.unlink(missing_ok=True)
    w = mw.MainWindow(_settings(og_tmp))
    try:
        assert not f.exists()
    finally:
        _close(w)


def test_startup_hooks_run_once_in_order_and_survive_a_failing_one(app, fresh_appdata, og_tmp, monkeypatch):
    for _ in range(3):
        QApplication.processEvents()            # (windows of earlier tests run their own hooks first)
    calls = []

    def boom(self):
        calls.append((self, "safety"))
        raise RuntimeError("测试")

    monkeypatch.setattr(mw.MainWindow, "_safety_startup", boom)
    monkeypatch.setattr(mw.MainWindow, "_bulk_startup", lambda self: calls.append((self, "bulk")))
    monkeypatch.setattr(mw.MainWindow, "_facets_refresh", lambda self: calls.append((self, "facets")))
    w = mw.MainWindow(_settings(og_tmp))
    try:
        assert calls == [], "the hooks wait for the event loop (the window is up then)"
        for _ in range(3):
            QApplication.processEvents()
        assert [c for who, c in calls if who is w] == ["safety", "bulk", "facets"]
    finally:
        _close(w)
    # a window that has shut down runs none of them
    calls.clear()
    w2 = mw.MainWindow(_settings(og_tmp))
    w2._exit_saved = True
    try:
        for _ in range(3):
            QApplication.processEvents()
        assert [c for who, c in calls if who is w2] == []
    finally:
        _close(w2)


def test_platform_state_after_the_exit_save_writes_nothing(win, monkeypatch):
    w = win
    saved = []
    monkeypatch.setattr(mw.MainWindow, "_save_waits", lambda self: saved.append("waits"))
    monkeypatch.setattr(w.s, "save", lambda: saved.append("settings"))
    w._exit_saved = True
    w.sched.pause_platform("weibo")
    for _ in range(3):
        QApplication.processEvents()
    assert saved == []


def test_the_exit_saves_a_pause_still_on_its_way(app, fresh_appdata, og_tmp):
    w = mw.MainWindow(_settings(og_tmp))
    try:
        w.sched.pause_platform("tiktok")        # (its queued signal is not delivered before the exit)
        w._shutdown()
    finally:
        _close(w)
    assert set(Settings.load().paused_platforms) == {"tiktok"}


def _web_spec(platform="instagram") -> TaskSpec:
    return TaskSpec(url="https://www.instagram.com/nasa/", platform=platform, kind="profile", out_dir="x",
                    options=TaskOptions(sleep=3.0, file_workers=4, chunks=4, speed_limit_kb=0))


def test_refresh_spec_takes_the_pacing_values_of_settings(win):
    w = win
    w.s.sleep = dict(w.s.sleep, instagram=10.0)
    w.s.file_workers, w.s.chunks_per_file, w.s.speed_limit_kb = 1, 1, 500
    spec = _web_spec()
    w._refresh_spec(spec)
    o = spec.options
    assert (o.sleep, o.file_workers, o.chunks, o.speed_limit_kb) == (10.0, 1, 1, 500)
    # a queued task follows at once when 设置 is saved (``_refresh_queued_specs``)
    st = w.sched.add(_web_spec())
    w.s.sleep = dict(w.s.sleep, instagram=12.0)
    w.s.speed_limit_kb = 0
    w._refresh_queued_specs()
    assert (st.spec.options.sleep, st.spec.options.speed_limit_kb) == (12.0, 0)


def test_refresh_spec_leaves_bt_tasks_on_their_own_settings(bt_open, win):
    w = win
    w.s.file_workers, w.s.speed_limit_kb = 1, 500
    spec = TaskSpec(url="magnet:?xt=urn:btih:" + "a" * 40, platform="bt", kind="single", out_dir="x",
                    options=TaskOptions(bt={}))
    w._refresh_spec(spec)
    d = TaskOptions()
    assert (spec.options.file_workers, spec.options.speed_limit_kb, spec.options.sleep) == (
        d.file_workers, d.speed_limit_kb, d.sleep)
