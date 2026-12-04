"""player_tools: A-B loop, bookmarks, resume memory, stepping, rotation, sleep timer (offline)."""
from __future__ import annotations

import subprocess
import time

import pytest
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

from cozone.gui.studio import player_tools as pt


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def settings(tmp_path):
    return lambda: QSettings(str(tmp_path / "ui.ini"), QSettings.IniFormat)


def _spin(qapp, pred=lambda: False, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        qapp.processEvents()
        if pred():
            return True
        time.sleep(0.01)
    return False


# ------------------------------------------------------------------ A-B
def test_ab_marks_loops_and_clears(qapp):
    jumps, states = [], []
    ab = pt.AbLoop(jumps.append)
    ab.changed.connect(states.append)
    assert ab.mark(10_000) == "a"
    assert ab.mark(10_300) == "a"  # under 500 ms
    assert not ab.on_position(60_000)
    assert ab.mark(20_000) == "ab"
    assert ab.points == (10_000, 20_000)
    assert not ab.on_position(19_999)
    assert ab.on_position(20_000) and jumps == [10_000]
    assert ab.mark(1) == "none" and ab.points == (None, None)
    assert states == ["a", "ab", "none"]
    ab.clear()
    ab.shutdown()
    ab.shutdown()
    assert ab.mark(5) == "none"


def test_ab_swaps_reversed_points(qapp):
    ab = pt.AbLoop(lambda _p: None)
    ab.mark(9000)
    ab.mark(3000)
    assert ab.points == (3000, 9000)


# ------------------------------------------------------------------ bookmarks
def test_bookmarks_sorted_merged_bounded(qapp):
    b = pt.BookmarkList()
    seen = []
    b.changed.connect(seen.append)
    assert b.add("k", 5000) and b.add("k", 1000)
    assert not b.add("k", 5900) and not b.add("", 1)
    assert b.list("k") == [1000, 5000]
    assert b.remove("k", 1000) and not b.remove("k", 1000)
    for i in range(200):
        b.add("m", i * 3000)
    assert len(b.list("m")) == pt.BOOKMARK_MAX
    b.list("m").clear()
    assert len(b.list("m")) == pt.BOOKMARK_MAX
    assert "k" in seen
    b.shutdown()
    b.shutdown()


# ------------------------------------------------------------------ resume
def test_resume_rules_and_lru(tmp_path, settings):
    r = pt.ResumeMemory(base_dir=tmp_path / "d", settings_factory=settings)
    r.put("a", 4999, 100_000)
    assert r.get("a") == 0
    r.put("a", 50_000, 100_000)
    assert r.get("a") == 50_000
    r.put("a", 96_000, 100_000)  # nearly done
    assert r.get("a") == 0
    r.put("b", 50_000, 60_000)  # 10 s left
    assert r.get("b") == 0
    for i in range(pt.RESUME_MAX + 5):
        r.put(f"k{i}", 9000, 0)
    assert r.get("k0") == 0 and r.get(f"k{pt.RESUME_MAX + 4}") == 9000
    assert not r.persistent and not (tmp_path / "d").exists()  # off: nothing on disk


def test_persistence_roundtrip_privacy_and_off_deletes(qapp, tmp_path, settings):
    base = tmp_path / "d"
    marks = pt.BookmarkList()
    r = pt.ResumeMemory(marks, base_dir=base, settings_factory=settings)
    r.put("AbC12", 60_000, 600_000)
    marks.add("AbC12", 7000)
    marks.add("https://secret.example/片名", 9000)
    r.put("https://secret.example/片名", 60_000, 600_000)
    assert r.set_persistent(True) == pt.PersistResult(True)
    r.shutdown()
    blob = b"".join(p.read_bytes() for p in base.iterdir())
    assert b"AbC12" in blob and b"http" not in blob and b"secret" not in blob and "片名".encode() not in blob

    marks2 = pt.BookmarkList()
    r2 = pt.ResumeMemory(marks2, base_dir=base, settings_factory=settings)  # follows the saved setting
    assert r2.persistent and r2.get("AbC12") == 60_000 and marks2.list("AbC12") == [7000]
    res = r2.set_persistent(False)
    assert res == pt.PersistResult(False, True, 1, True)
    assert not (base / pt.BOOKMARK_FILE).exists()
    assert b"AbC12" not in b"".join(p.read_bytes() for p in base.iterdir())
    assert r2.get("AbC12") == 60_000  # RAM keeps it for this session
    assert r2.set_persistent(False).deleted_positions == 0
    r2.shutdown()
    r2.shutdown()
    assert not pt.ResumeMemory(base_dir=base, settings_factory=settings).persistent


def test_off_keeps_rows_of_others(tmp_path, settings):
    from cozone.core.cinema_models import CinemaItem
    from cozone.core.cinema_store import CinemaStore

    store = CinemaStore(base_dir=tmp_path)
    store.record_progress(CinemaItem(key="other", title="t", source_id="x", source_name="x"), route_name="",
                          episode_index=0, episode_name="", episode_url="", position_ms=1, duration_ms=2)
    r = pt.ResumeMemory(base_dir=tmp_path, settings_factory=settings)
    r.set_persistent(True)
    assert r.get("other") == 0
    r.put("mine", 60_000, 0)
    assert r.set_persistent(False).deleted_positions == 1
    assert store.get_progress("other") is not None


def test_io_errors_are_swallowed(qapp, tmp_path, settings):
    blocked = tmp_path / "file"
    blocked.write_text("x")
    r = pt.ResumeMemory(pt.BookmarkList(), base_dir=blocked / "sub", settings_factory=settings)
    assert r.set_persistent(True) == pt.PersistResult(False, False)
    r.put("k", 9000, 0)
    assert r.get("k") == 9000

    def boom():
        raise OSError("no settings")

    assert not pt.ResumeMemory(base_dir=tmp_path, settings_factory=boom).persistent


def test_corrupt_bookmark_file(qapp, tmp_path, settings):
    (tmp_path / pt.BOOKMARK_FILE).write_text("{bad", encoding="utf-8")
    marks = pt.BookmarkList()
    assert pt.ResumeMemory(marks, base_dir=tmp_path, settings_factory=settings).set_persistent(True).enabled
    assert marks.list("x") == []


# ------------------------------------------------------------------ sleep timer
def test_sleep_timer(qapp):
    now, fired, ticks = [100.0], [], []
    s = pt.SleepTimer(lambda: fired.append(1), clock=lambda: now[0])
    s.tick.connect(ticks.append)
    s.set(1)
    assert s.mode == "timer" and s.remaining() == 60
    now[0] += 30
    s._on_tick()
    assert ticks[-1] == 30 and not fired
    now[0] += 31
    s._on_tick()
    s._on_tick()
    assert fired == [1] and s.mode == "off" and s.remaining() == 0
    assert not s.notify_finished()
    s.set("end")
    assert s.remaining() == -1 and s.notify_finished() and fired == [1, 1] and not s.notify_finished()
    s.set("rubbish")
    assert s.mode == "off"
    s.shutdown()
    s.shutdown()
    s.set(5)
    assert s.mode == "off"


# ------------------------------------------------------------------ stepping
class _FakeMp:
    def __init__(self, dur=10_000, pos=5000):
        self.d, self.p, self.paused = dur, pos, 0

    def duration(self):
        return self.d

    def position(self):
        return self.p

    def pause(self):
        self.paused += 1

    def setPosition(self, v):
        self.p = v


class _Holder:
    def __init__(self, mp):
        self._mp = mp


def test_stepper_moves_and_clamps():
    mp = _FakeMp()
    s = pt.FrameStepper(lambda: _Holder(mp))
    assert s.step(1) == 5040 and s.step(-1) == 5000 and mp.paused == 2
    mp.p = 10
    assert s.step(-1) == 0
    mp.p = 9990
    assert s.step(1) == 9999
    assert pt.FrameStepper(lambda: None).step() == -1
    assert pt.FrameStepper(lambda: _Holder(_FakeMp(dur=0))).step() == -1


# ------------------------------------------------------------------ transform on real frames
@pytest.fixture(scope="module")
def clip(tmp_path_factory):
    ff = pytest.importorskip("imageio_ffmpeg").get_ffmpeg_exe()
    out = tmp_path_factory.mktemp("clip") / "c.mp4"
    subprocess.run([ff, "-v", "error", "-f", "lavfi", "-i", "testsrc=size=160x90:rate=25:duration=8",
                    "-pix_fmt", "yuv420p", str(out)], check=True, timeout=60)
    return out


def test_transform_state_without_player(qapp):
    t = pt.FrameTransform(lambda: None)
    seen = []
    t.transform_changed.connect(lambda r, m: seen.append((r, m)))
    assert [t.rotate() for _ in range(4)] == [90, 180, 270, 0]
    assert t.toggle_mirror() and t.active
    t.reset()
    t.reset()
    assert not t.active and seen[-1] == (0, False) and len(seen) == 6
    t.shutdown()
    t.shutdown()
    t.rotate()
    assert t.rotation == 0


def test_transform_frames_keep_flowing_and_hooks_survive(qapp, clip):
    from cozone.core.cinema_models import CinemaItem
    from cozone.gui.studio.javdb_player_host import JavdbPlayerHost

    host = JavdbPlayerHost(lambda: None)
    host.resize(800, 600)
    host.show()
    player = host.player
    item = CinemaItem(key="k", title="t", source_id="s", source_name="s")
    tf = pt.FrameTransform(lambda: player)
    tf.transform_changed.connect(lambda *_a: host._attach_media_player_hooks(player._mp))
    try:
        assert host.play_candidate(item, clip.as_uri())
        assert _spin(qapp, lambda: host._first_frame_observed)
        widget_sink = player._video_widget.videoSink()
        assert player.video_sink() is widget_sink

        tf.rotate()
        tf.toggle_mirror()
        assert player.video_sink() is not widget_sink and host._hooked_sink is player.video_sink()
        got = []
        widget_sink.videoFrameChanged.connect(got.append)
        assert _spin(qapp, lambda: len(got) >= 5)
        shown = widget_sink.videoFrame()
        assert int(shown.rotation().value) == 90 and shown.mirrored()

        # a new source keeps the transform and its evidence hooks
        assert host.play_candidate(item, clip.as_uri())
        host._first_frame_observed = False
        got.clear()
        assert _spin(qapp, lambda: host._first_frame_observed and len(got) >= 3)

        # paused picture turns at once
        player._mp.pause()
        _spin(qapp, timeout=0.3)
        tf.rotate()
        assert int(widget_sink.videoFrame().rotation().value) == 180

        # a recreated media player is picked up
        player._mp.stop()
        old, player._mp = player._mp, None
        old.deleteLater()
        player._audio_out = None
        assert host.play_candidate(item, clip.as_uri())
        assert _spin(qapp, lambda: player._mp is not None and tf._mp is player._mp)
        assert player.video_sink() is tf._sink

        tf.reset()
        assert player.video_sink() is player._video_widget.videoSink()
        fresh = []
        player.video_sink().videoFrameChanged.connect(fresh.append)
        player._mp.play()
        assert _spin(qapp, lambda: len(fresh) >= 3)
        assert int(player.video_sink().videoFrame().rotation().value) == 0

        tf.rotate()
        tf.shutdown()
        tf.shutdown()
        assert player.video_sink() is player._video_widget.videoSink()
    finally:
        tf.shutdown()
        host.shutdown()
        host.deleteLater()
        qapp.processEvents()
