"""v0.90: shared player fixes - resume ordering (HLS), hidden actions, picture-in-picture wiring (offline)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from PySide6.QtCore import QPoint
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication, QMenu

from cozone.core.cinema_models import CinemaItem, PlayEpisode, PlayRoute
from cozone.gui.studio import cinema_player as cp
from cozone.gui.studio.cinema_player import CinemaPlayerWidget


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


class FakeMP:
    def __init__(self):
        self.pos = 0
        self.seeks = []

    def position(self):
        return self.pos

    def setPosition(self, ms):
        self.seeks.append(ms)

    def stop(self):
        pass

    play = pause = stop

    def setSource(self, _url):
        self.pos = 0

    def videoSink(self):
        return None


EP = PlayEpisode(name="e", url="https://cdn.example.com/a.m3u8", index=0)
ITEM = CinemaItem(key="k", title="片名", source_id="s", source_name="S", vod_id="1")
ROUTE = PlayRoute(name="r", source_id="s", source_name="S", episodes=(EP,), is_direct_stream=True)


@pytest.fixture
def rig(qapp, monkeypatch, tmp_path):
    made = []

    def make(live=False):
        host = SimpleNamespace(s=SimpleNamespace(out_dir=str(tmp_path), proxy_for=lambda _k: ""))
        w = CinemaPlayerWidget(host, live_mode=live)
        w.set_prefs_dir(tmp_path)
        mp = FakeMP()
        w._mp = mp
        clock = SimpleNamespace(t=1000.0)
        monkeypatch.setattr(cp.time, "monotonic", lambda: clock.t)
        monkeypatch.setattr(w._proxy, "register_stream", lambda *a, **k: "http://127.0.0.1:1/x")
        monkeypatch.setattr(w, "_refresh_media_info", lambda: None)
        msgs, snaps = [], []
        w.status_message.connect(msgs.append)
        w.progress_snapshot.connect(lambda *a: snaps.append(a[5]))

        def at(pos, dt=0.1):
            clock.t += dt
            mp.pos = pos
            w._on_pos(pos)

        made.append(w)
        return SimpleNamespace(w=w, mp=mp, at=at, msgs=msgs, snaps=snaps, clock=clock)

    yield make
    for w in made:
        w._mp = None
        w.shutdown()
        w.deleteLater()


def test_resume_waits_for_real_progress(rig):
    r = rig()
    r.w.play_episode(ITEM, ROUTE, EP, resume_ms=60_000)
    r.w._on_dur(600_000)
    assert r.mp.seeks == []  # a seek here is dropped by the ffmpeg backend for HLS
    r.at(0)
    assert r.mp.seeks == []
    r.at(40)
    assert r.mp.seeks == [60_000] and not r.msgs
    r.at(60_000, 0.1)  # an immediate echo of the target is no proof yet
    assert not r.msgs
    r.at(60_500, 0.5)
    assert r.msgs == ["已自动续播至 " + cp._fmt_ms(60_000)]
    assert r.w._pending_seek_ms == 0
    r.at(61_000, 5)
    assert r.mp.seeks == [60_000]


def test_position_before_duration(rig):
    r = rig()
    r.w.play_episode(ITEM, ROUTE, EP, resume_ms=60_000)
    r.at(30)
    assert r.mp.seeks == []
    r.w._on_dur(600_000)
    assert r.mp.seeks == [60_000]


def test_dropped_seek_is_retried_then_given_up_visibly(rig):
    r = rig()
    r.w.play_episode(ITEM, ROUTE, EP, resume_ms=60_000)
    r.w._on_dur(600_000)
    for pos in range(100, 14_000, 500):
        r.at(pos, 0.5)
    assert r.mp.seeks == [60_000] * 3
    assert len(r.msgs) == 1 and "未成功" in r.msgs[0]
    assert r.w._pending_seek_ms == 0


def test_echo_then_drop_is_retried(rig):
    r = rig()
    r.w.play_episode(ITEM, ROUTE, EP, resume_ms=60_000)
    r.w._on_dur(600_000)
    r.at(40)
    r.at(60_000, 0.05)
    r.at(300, 0.2)
    r.at(3_000, 2.6)
    assert r.mp.seeks == [60_000, 60_000]


def test_progress_is_not_saved_until_resume_lands(rig):
    r = rig()
    r.w.play_episode(ITEM, ROUTE, EP, resume_ms=60_000)
    r.w._on_dur(600_000)
    r.at(1_200)
    r.w._emit_progress()
    assert r.snaps == []
    r.at(60_100, 1)
    r.w._emit_progress()
    assert r.snaps == [60_100]


def test_user_seek_cancels_resume(rig):
    r = rig()
    r.w.play_episode(ITEM, ROUTE, EP, resume_ms=60_000)
    r.w._on_dur(600_000)
    r.w._jump_to_ms(5_000)
    r.at(5_000)
    r.at(9_000, 5)
    assert r.mp.seeks == [5_000]
    r.w._emit_progress()
    assert r.snaps == [9_000]


def test_new_playback_drops_the_old_resume(rig):
    r = rig()
    r.w.play_episode(ITEM, ROUTE, EP, resume_ms=60_000)
    r.w._on_dur(600_000)
    r.w.play_episode(ITEM, ROUTE, EP, resume_ms=0)
    r.w._on_dur(600_000)
    r.at(40)
    assert r.mp.seeks == []
    r.w.play_episode(ITEM, ROUTE, EP, resume_ms=60_000)
    r.w._on_dur(600_000)
    r.w.stop_playback()
    r.at(40)
    assert r.mp.seeks == []


def test_intro_skip_uses_the_same_path_and_yields_to_resume(rig):
    r = rig()
    r.w._skip_intro_sec = 90
    r.w.play_episode(ITEM, ROUTE, EP, resume_ms=0)
    r.w._on_dur(600_000)
    assert r.mp.seeks == []
    r.at(40)
    assert r.mp.seeks == [90_000]
    r.at(90_200, 1)
    r.mp.seeks.clear()
    r.w._on_dur(601_000)  # HLS refines its duration: not skipped a second time
    r.at(91_000, 5)
    assert r.mp.seeks == []
    r.w.play_episode(ITEM, ROUTE, EP, resume_ms=60_000)
    r.w._on_dur(600_000)
    r.at(40)
    assert r.mp.seeks == [60_000]


def test_resume_near_the_end_is_ignored(rig):
    r = rig()
    r.w.play_episode(ITEM, ROUTE, EP, resume_ms=599_000)
    r.w._on_dur(600_000)
    r.at(40)
    assert r.mp.seeks == []


def test_stall_retry_keeps_the_wanted_position(rig, monkeypatch):
    r = rig()
    r.w.play_episode(ITEM, ROUTE, EP, resume_ms=60_000)
    r.w._on_dur(600_000)
    r.at(40)
    seen = []
    monkeypatch.setattr(r.w, "is_playing", lambda: True)
    monkeypatch.setattr(r.w, "play_episode", lambda *a, **k: seen.append(k["resume_ms"]))
    r.w._stall_since = r.clock.t
    r.clock.t += 300
    r.w._check_mid_playback_stall()
    assert seen == [60_000]


def test_live_never_auto_seeks(rig):
    r = rig(live=True)
    r.w.play_episode(ITEM, ROUTE, EP, resume_ms=60_000)
    r.w._on_dur(600_000)
    r.at(40)
    assert r.mp.seeks == []


# ---------------------------------------------------------------- hidden actions


def _menu_texts(monkeypatch, open_menu):
    texts = []

    def walk(menu):
        for act in menu.actions():
            texts.append(act.text())
            if act.menu() is not None:
                walk(act.menu())

    class Menu(QMenu):
        def exec(self, *_a):
            walk(self)

    monkeypatch.setattr(cp, "QMenu", Menu)
    open_menu()
    return texts


ALL = {"online_subtitle", "copy_url", "download", "retry_sources", "episodes", "record", "widescreen"}


def test_hidden_actions_default_shows_everything_and_all_hides(rig, monkeypatch):
    r = rig()
    w = r.w
    w._cur_item, w._cur_route, w._cur_episode = ITEM, ROUTE, EP
    banned = ("搜索字幕", "复制源流", "离线缓存", "上一集", "下一集")

    def both():
        return _menu_texts(
            monkeypatch, lambda: (w._open_player_settings_menu(), w._open_video_context_menu(QPoint(0, 0)))
        )

    before = both()
    assert all(any(b in t for t in before) for b in banned)
    w.set_hidden_actions(ALL)
    after = both()
    assert not [t for t in after if any(b in t for b in banned) and "自动连播" not in t]
    assert any("载入本地字幕" in t for t in after) and any("截取" in t for t in after)
    w.show_friendly_error("x", no_routes=True)
    assert all(
        b.isHidden()
        for b in (w._error_retry_btn, w._error_search_alt_btn, w._error_search_4k_btn, w._error_list_btn)
    )
    w.show_friendly_error("x")
    assert w._error_retry_btn.isHidden() and not w._error_ext_btn.isHidden()
    for fs in (True, False):
        w.set_fullscreen_state(fs)
        assert w.widescreen_btn.isHidden() and w.fs_drawer_btn.isHidden()
    w.set_live_mode(False)
    assert w.next_ep_btn.isHidden()
    hits = []
    for sig in (w.prev_episode_requested, w.next_episode_requested):
        sig.connect(lambda: hits.append(1))
    w.download_episode_requested.connect(lambda *_a: hits.append(2))
    w._request_next_channel()
    w._request_previous_channel()
    w._emit_download_current()
    assert hits == []
    w.set_hidden_actions(set())
    assert not w.next_ep_btn.isHidden()
    w._request_next_channel()
    assert hits == [1]


def test_hidden_online_subtitle_opens_the_local_picker(rig, monkeypatch):
    r = rig()
    picked = []
    monkeypatch.setattr(r.w, "_pick_external_subtitle", lambda: picked.append(1))
    r.w.set_hidden_actions({"online_subtitle"})
    r.w._open_subtitle_dialog()
    assert picked == [1]


@pytest.mark.parametrize("allow", [True, False])
def test_screenshot_name_and_confirm(rig, monkeypatch, tmp_path, allow):
    r = rig()
    img = QImage(8, 8, QImage.Format_RGB32)
    img.fill(0)
    frame = SimpleNamespace(isValid=lambda: True, toImage=lambda: img)
    monkeypatch.setattr(r.mp, "videoSink", lambda: SimpleNamespace(videoFrame=lambda: frame))
    r.w._cur_item, r.w._video_widget = ITEM, SimpleNamespace(unsetCursor=lambda: None)
    asked = []
    r.w.screenshot_name_for = lambda: "ABC-101"
    r.w.screenshot_confirm = lambda p: asked.append(p) or allow
    out = r.w.capture_screenshot()
    r.w._video_widget = None
    assert len(asked) == 1 and "ABC-101" in asked[0] and "片名" not in asked[0]
    assert bool(out) is allow
    assert (tmp_path / "CinemaScreenshots").exists() is allow


# ---------------------------------------------------------------- picture in picture


class FakeSink:
    def __init__(self):
        self.slots = []
        self.videoFrameChanged = SimpleNamespace(connect=self.slots.append, disconnect=self.slots.remove)


@pytest.fixture
def win(qapp, monkeypatch, tmp_path):
    for k, v in (("OG_DISABLE_BRIDGE", "1"), ("OG_SKIP_ONBOARDING", "1"), ("OG_INTENT_PROBE", "0")):
        monkeypatch.setenv(k, v)
    monkeypatch.setattr("cozone.gui.studio.page_live.probe_channels", lambda *a, **kw: [])
    from cozone.core.settings import Settings
    from cozone.gui.studio.window import StudioWindow

    w = StudioWindow(Settings(out_dir=str(tmp_path)))
    if w.page_cinema is not None:
        w.page_cinema._init_load_timer.stop()
    w.show()
    qapp.processEvents()
    yield w
    w.quit_app(force=True) if not getattr(w, "_shut", False) else None
    w.deleteLater()


@pytest.mark.parametrize("ws, other", [("cinema", "live"), ("live", "music")])
def test_pip_opens_keeps_playing_restores_and_closes(win, qapp, monkeypatch, ws, other):
    win.switch_workspace(ws)
    qapp.processEvents()
    page = win.page_cinema if ws == "cinema" else win.page_live
    player = page.player if ws == "cinema" else page._ensure_player()
    assert player is not None
    sink = FakeSink()
    monkeypatch.setattr(player, "video_sink", lambda: sink)
    stops = []
    name = "pause_if_playing" if ws == "cinema" else "stop_playback"
    monkeypatch.setattr(page, name, lambda *a, **k: stops.append(name))

    player.pip_requested.emit()  # the real 「小窗」 wiring; used to raise TypeError
    assert win.pip_window.is_active and win.pip_window.owner_workspace == ws
    assert win.pip_window._player is player and len(sink.slots) == 1
    assert win._is_pip_keeping(ws)

    win.switch_workspace(other)
    qapp.processEvents()
    assert stops == [] and win._is_pip_keeping(ws)

    win.pip_window._emit_restore()
    qapp.processEvents()
    assert not win.pip_window.is_active and sink.slots == []
    assert win._current_workspace == ws  # the owner, not whatever page was open

    player.pip_requested.emit()
    assert win.pip_window.is_active
    stops.clear()
    win.pip_window._emit_close()  # 「关闭小窗并停止播放」
    assert not win.pip_window.is_active and stops
    player.pip_requested.emit()
    player.pip_requested.emit()  # toggles off
    assert not win.pip_window.is_active


def test_pip_window_serves_another_owner(qapp):
    from cozone.gui.studio.pip_window import MiniPiPWindow

    sink, hits = FakeSink(), []
    emit = lambda n: SimpleNamespace(emit=lambda: hits.append(n))  # noqa: E731
    player = SimpleNamespace(
        video_sink=lambda: sink, toggle_play=lambda: hits.append("play"),
        prev_episode_requested=emit("prev"), next_episode_requested=emit("next"),
    )
    w = MiniPiPWindow(None)
    out = []
    w.restore_requested.connect(out.append)
    w.attach("javdb", player, "ABC-101")
    w._on_prev()
    w._on_next()
    w._on_toggle_play()
    assert hits == ["prev", "next", "play"]
    w.set_frame_cap(20)
    assert w._min_frame_gap == pytest.approx(0.048)
    w._emit_restore()
    assert out == ["javdb"] and sink.slots == []
    w.deleteLater()


@pytest.mark.parametrize("stuck, want", [(True, 0), (True, 7), (False, 7)])
def test_gui_exit_with_a_stuck_worker_keeps_the_exit_code(stuck, want):
    """A worker stuck in a network call at exit used to abort the process (0xC0000409, QThread destroyed)."""
    import subprocess
    import sys
    from pathlib import Path

    code = chr(10).join((
        "import sys, time",
        "from PySide6.QtWidgets import QApplication, QWidget",
        "app = QApplication([])",
        "keep = QWidget()",
        "from cozone import __main__ as m",
        "from cozone.gui import qthreads as q",
        "q.EXIT_WAIT_MS = 300",
        f"w = q.FnWorker(lambda stop: time.sleep({20 if stuck else 0}))",
        "w.start(); time.sleep(0.2); w.cancel(); q.release(w); del w",
        f"sys.exit(m._leave_gui({want}))",
    ))
    proc = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[1],
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == want, proc.stderr[-400:]
    assert "Destroyed while thread" not in proc.stderr
